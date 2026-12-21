/**
 * Zetaris 2.4.x Looker Studio Community Connector (Google Apps Script, V8)
 *
 * Connects Looker Studio to Zetaris over the Zetaris 2.4.x REST API:
 *   - POST /api/auth/login
 *   - POST /api/proxy/sql-editor/sqls/run-query
 *
 * Authentication uses PATH_USER_PASS:
 *   - Path:     Zetaris HTTPS base URL (e.g. https://zetaris.example.com)
 *   - Username: Zetaris account email
 *   - Password: Zetaris account password
 *
 * Pass-through authentication preserves Zetaris deny-by-default governance,
 * row filters, and column policies for the signed-in user.
 */

var cc = DataStudioApp.createCommunityConnector();

var PROP_BASE_URL = 'zetaris.baseUrl';
var PROP_USERNAME = 'zetaris.username';
var PROP_PASSWORD = 'zetaris.password';
var CACHE_TOKEN_KEY = 'zetaris.jwt.idToken';
var CACHE_ORG_KEY = 'zetaris.jwt.orgId';
var CACHE_TTL_SECONDS = 1800; // 30 minutes (Apps Script UserCache max is 6h)
var DEFAULT_ROW_LIMIT = 50000;

var WRITE_STMT_RE = /^\s*(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|MERGE|REPLACE|COPY)\b/i;

// ---------------------------------------------------------------------------
// Authentication
// ---------------------------------------------------------------------------

function getAuthType() {
  return cc
    .newAuthTypeResponse()
    .setAuthType(cc.AuthType.PATH_USER_PASS)
    .build();
}

function setCredentials(request) {
  var creds = (request && request.pathUserPass) || {};
  var baseUrl = normalizeBaseUrl_(creds.path);
  var username = String(creds.username || '').trim();
  var password = String(creds.password || '');

  if (!baseUrl || !username || !password) {
    return { errorCode: 'INVALID_CREDENTIALS' };
  }

  try {
    var session = loginToZetaris_(baseUrl, username, password);
    var userProps = PropertiesService.getUserProperties();
    userProps.setProperties(
      {
        'zetaris.baseUrl': baseUrl,
        'zetaris.username': username,
        'zetaris.password': password
      },
      true
    );
    cacheSession_(session.token, session.orgId);
    return { errorCode: 'NONE' };
  } catch (err) {
    return { errorCode: 'INVALID_CREDENTIALS' };
  }
}

function isAuthValid() {
  var stored = getStoredCredentials_();
  if (!stored) {
    return false;
  }
  var cached = getCachedSession_();
  if (cached && cached.token) {
    return true;
  }
  try {
    var session = loginToZetaris_(stored.baseUrl, stored.username, stored.password);
    cacheSession_(session.token, session.orgId);
    return true;
  } catch (err) {
    return false;
  }
}

function resetAuth() {
  var userProps = PropertiesService.getUserProperties();
  userProps.deleteProperty(PROP_BASE_URL);
  userProps.deleteProperty(PROP_USERNAME);
  userProps.deleteProperty(PROP_PASSWORD);
  clearCachedSession_();
}

function isAdminUser() {
  return false;
}

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

function getConfig(request) {
  var config = cc.getConfig();

  config
    .newInfo()
    .setId('instructions')
    .setText(
      'Query Zetaris Unified Semantic Layer views and tables in place across 88 connectors. ' +
        'Leave Organization ID blank to auto-detect from your Zetaris login.'
    );

  config
    .newTextInput()
    .setId('orgId')
    .setName('Organization ID (optional)')
    .setHelpText('Overrides the X-Org-ID header returned by /api/auth/login. Leave blank for auto-detection.')
    .setPlaceholder('Auto-detected');

  config
    .newSelectSingle()
    .setId('queryMode')
    .setName('Query Mode')
    .setHelpText('Choose a Unified Semantic Layer view/table or supply custom governed SQL.')
    .addOption(
      config
        .newOptionBuilder()
        .setLabel('Unified Semantic Layer View / Table')
        .setValue('table')
    )
    .addOption(
      config
        .newOptionBuilder()
        .setLabel('Custom Governed SQL')
        .setValue('sql')
    );

  config
    .newTextInput()
    .setId('tableName')
    .setName('View or Table Name (for View / Table mode)')
    .setHelpText('Fully qualified name, e.g. lightning.metastore.sales.quarterly_metrics')
    .setPlaceholder('lightning.metastore.namespace.view_name');

  config
    .newTextArea()
    .setId('customSql')
    .setName('Custom Governed SQL (for Custom SQL mode)')
    .setHelpText(
      'Read-only SELECT query. Optional placeholders {{START_DATE}} and {{END_DATE}} (YYYY-MM-DD) ' +
        'are substituted when date-range pushdown is enabled.'
    )
    .setPlaceholder(
      "SELECT region, SUM(revenue) AS total_revenue FROM lightning.metastore.sales.quarterly_metrics WHERE order_date BETWEEN '{{START_DATE}}' AND '{{END_DATE}}' GROUP BY region"
    );

  config
    .newCheckbox()
    .setId('enableDateRange')
    .setName('Enable Date-Range Pushdown ({{START_DATE}} / {{END_DATE}})')
    .setHelpText('Requires a date range in Looker Studio reports and injects YYYY-MM-DD bounds into Custom SQL.');

  config
    .newTextInput()
    .setId('rowLimit')
    .setName('Maximum Rows per Query')
    .setHelpText('Default 50000 (Apps Script responses are capped at 50 MB / 1M rows).')
    .setPlaceholder('50000');

  var params = (request && request.configParams) || {};
  if (params.enableDateRange === true || params.enableDateRange === 'true') {
    config.setDateRangeRequired(true);
  }

  return config.build();
}

// ---------------------------------------------------------------------------
// Schema Discovery
// ---------------------------------------------------------------------------

function getSchema(request) {
  var configParams = (request && request.configParams) || {};
  var fields = getFields_(configParams);
  return { schema: fields.build() };
}

function getFields_(configParams) {
  var fields = cc.getFields();
  var mode = String(configParams.queryMode || 'table');
  var columns = [];

  if (mode === 'table') {
    var tableName = requireTableName_(configParams);
    columns = describeZetarisTable_(tableName, configParams);
  }

  if (!columns.length) {
    var probeSql = buildQuerySql_(configParams, null, true);
    var res = runZetarisQuery_(probeSql, 1, configParams);
    columns = inferColumnsFromQueryResult_(res);
  }

  if (!columns.length) {
    throwUserError_('No columns were returned by Zetaris for this view or SQL query.');
  }

  columns.forEach(function (col) {
    addFieldFromZetarisColumn_(fields, col.name, col.type);
  });

  return fields;
}

function describeZetarisTable_(tableName, configParams) {
  try {
    var res = runZetarisQuery_('DESCRIBE ' + tableName, 500, configParams);
    var rows = (res && res.data) || [];
    var cols = [];
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      if (!row || !row.length) {
        continue;
      }
      var name = String(row[0] || '').trim();
      if (!name || name.indexOf('#') === 0) {
        if (name.indexOf('#') === 0) {
          break;
        }
        continue;
      }
      var lower = name.toLowerCase();
      if (lower === 'col_name' || lower === 'column_name') {
        continue;
      }
      var dataType = row.length > 1 && row[1] ? String(row[1]).trim() : 'string';
      cols.push({ name: name, type: dataType });
    }
    return cols;
  } catch (err) {
    return [];
  }
}

function inferColumnsFromQueryResult_(res) {
  var headers = (res && res.headers) || [];
  var sampleRow = res && res.data && res.data.length ? res.data[0] : [];
  var cols = [];
  for (var i = 0; i < headers.length; i++) {
    var h = headers[i];
    var colName = typeof h === 'object' && h !== null ? String(h.name || h.columnName || 'col_' + i) : String(h);
    var colType = typeof h === 'object' && h !== null && h.type ? String(h.type) : inferTypeFromValue_(sampleRow[i]);
    cols.push({ name: colName, type: colType });
  }
  return cols;
}

function inferTypeFromValue_(val) {
  if (val === null || val === undefined) {
    return 'string';
  }
  if (typeof val === 'boolean') {
    return 'boolean';
  }
  if (typeof val === 'number') {
    return Math.floor(val) === val ? 'bigint' : 'double';
  }
  var s = String(val);
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/.test(s) || /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(s)) {
    return 'timestamp';
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) {
    return 'date';
  }
  return 'string';
}

function addFieldFromZetarisColumn_(fields, name, rawType) {
  var types = cc.FieldType;
  var aggs = cc.AggregationType;
  var base = String(rawType || 'string')
    .trim()
    .toLowerCase()
    .split(/[<(]/)[0];

  var fieldId = sanitizeFieldId_(name);

  if (
    base === 'bigint' ||
    base === 'int' ||
    base === 'integer' ||
    base === 'smallint' ||
    base === 'tinyint' ||
    base === 'double' ||
    base === 'float' ||
    base === 'decimal' ||
    base === 'numeric' ||
    base === 'real'
  ) {
    fields
      .newMetric()
      .setId(fieldId)
      .setName(name)
      .setType(types.NUMBER)
      .setAggregation(aggs.SUM);
    return;
  }

  if (base === 'boolean' || base === 'bool') {
    fields
      .newDimension()
      .setId(fieldId)
      .setName(name)
      .setType(types.BOOLEAN);
    return;
  }

  if (base === 'date') {
    fields
      .newDimension()
      .setId(fieldId)
      .setName(name)
      .setType(types.YEAR_MONTH_DAY);
    return;
  }

  if (base === 'timestamp' || base === 'timestamp_ntz' || base === 'datetime') {
    fields
      .newDimension()
      .setId(fieldId)
      .setName(name)
      .setType(types.YEAR_MONTH_DAY_SECOND);
    return;
  }

  fields
    .newDimension()
    .setId(fieldId)
    .setName(name)
    .setType(types.TEXT);
}

// ---------------------------------------------------------------------------
// Data Retrieval
// ---------------------------------------------------------------------------

function getData(request) {
  var configParams = (request && request.configParams) || {};
  var requestedFieldIds = ((request && request.fields) || []).map(function (f) {
    return f.name;
  });

  var allFields = getFields_(configParams);
  var requestedFields = requestedFieldIds.length
    ? allFields.forIds(requestedFieldIds)
    : allFields;

  var limit = parseRowLimit_(configParams.rowLimit);
  var sql = buildQuerySql_(configParams, request && request.dateRange, false);
  var result = runZetarisQuery_(sql, limit, configParams);

  var headers = (result && result.headers) || [];
  var headerIndexById = {};
  for (var i = 0; i < headers.length; i++) {
    var h = headers[i];
    var hName = typeof h === 'object' && h !== null ? String(h.name || h.columnName || '') : String(h);
    headerIndexById[sanitizeFieldId_(hName)] = i;
  }

  var requestedFieldList = requestedFields.asArray();
  var rawRows = (result && result.data) || [];
  var rows = rawRows.map(function (rawRow) {
    var values = requestedFieldList.map(function (field) {
      var idx = headerIndexById[field.getId()];
      var val = idx !== undefined && idx < rawRow.length ? rawRow[idx] : null;
      return formatValueForLookerStudio_(val, field.getType());
    });
    return { values: values };
  });

  return {
    schema: requestedFields.build(),
    rows: rows
  };
}

function formatValueForLookerStudio_(val, fieldType) {
  if (val === null || val === undefined) {
    return null;
  }
  var types = cc.FieldType;
  if (fieldType === types.NUMBER) {
    var num = Number(val);
    return isNaN(num) ? null : num;
  }
  if (fieldType === types.BOOLEAN) {
    if (typeof val === 'boolean') {
      return val;
    }
    var s = String(val).toLowerCase();
    return s === 'true' || s === '1' || s === 't';
  }
  if (fieldType === types.YEAR_MONTH_DAY) {
    var dMatch = String(val).match(/^(\d{4})-(\d{2})-(\d{2})/);
    return dMatch ? dMatch[1] + dMatch[2] + dMatch[3] : String(val).replace(/-/g, '').slice(0, 8);
  }
  if (fieldType === types.YEAR_MONTH_DAY_SECOND) {
    var tsMatch = String(val).match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})/);
    if (tsMatch) {
      return tsMatch[1] + tsMatch[2] + tsMatch[3] + tsMatch[4] + tsMatch[5] + tsMatch[6];
    }
    return String(val).replace(/[^0-9]/g, '').slice(0, 14);
  }
  return String(val);
}

// ---------------------------------------------------------------------------
// Zetaris 2.4.x REST Client
// ---------------------------------------------------------------------------

function loginToZetaris_(baseUrl, username, password) {
  var url = baseUrl + '/api/auth/login';
  var resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      'X-Request-ID': Utilities.getUuid()
    },
    payload: JSON.stringify({
      username: username,
      password: password
    }),
    muteHttpExceptions: true
  });

  var code = resp.getResponseCode();
  var text = resp.getContentText() || '{}';
  var body = safeJsonParse_(text);

  if (code !== 200 || !body || typeof body !== 'object') {
    throw new Error('Zetaris authentication failed (HTTP ' + code + ').');
  }

  var dataObj = body.data && typeof body.data === 'object' ? body.data : {};
  var token = body.idToken || body.token || dataObj.token || body.accessToken;
  var userObj = body.user || dataObj.user || body;
  var orgId = userObj.orgId || userObj.organizationId || body.orgId || 1;

  if (!token) {
    throw new Error('Zetaris login succeeded but no JWT token was present in response.');
  }

  return { token: String(token), orgId: String(orgId) };
}

function runZetarisQuery_(sql, limit, configParams) {
  if (WRITE_STMT_RE.test(sql)) {
    throwUserError_('Only read-only SELECT and DESCRIBE queries are permitted by this connector.');
  }

  var creds = getStoredCredentials_();
  if (!creds) {
    throwUserError_('Zetaris credentials are missing. Please reconnect and sign in again.');
  }

  var session = getCachedSession_();
  if (!session || !session.token) {
    session = loginToZetaris_(creds.baseUrl, creds.username, creds.password);
    cacheSession_(session.token, session.orgId);
  }

  var overrideOrgId = configParams && configParams.orgId ? String(configParams.orgId).trim() : '';
  var effectiveOrgId = overrideOrgId || session.orgId || '1';

  var attempt = executeQueryHttp_(creds.baseUrl, session.token, effectiveOrgId, sql, limit);
  if (attempt.code === 401) {
    // Re-authenticate once on expired JWT
    clearCachedSession_();
    session = loginToZetaris_(creds.baseUrl, creds.username, creds.password);
    cacheSession_(session.token, session.orgId);
    effectiveOrgId = overrideOrgId || session.orgId || '1';
    attempt = executeQueryHttp_(creds.baseUrl, session.token, effectiveOrgId, sql, limit);
  }

  if (attempt.code !== 200 || !attempt.body || typeof attempt.body !== 'object') {
    var detail = extractSafeErrorMessage_(attempt.body, attempt.code);
    throwUserError_('Zetaris query failed: ' + detail);
  }

  return attempt.body;
}

function executeQueryHttp_(baseUrl, token, orgId, sql, limit) {
  var url = baseUrl + '/api/proxy/sql-editor/sqls/run-query';
  var resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      'X-Org-ID': String(orgId),
      'X-Request-ID': Utilities.getUuid()
    },
    payload: JSON.stringify({
      sql: sql,
      limit: limit
    }),
    muteHttpExceptions: true
  });

  return {
    code: resp.getResponseCode(),
    body: safeJsonParse_(resp.getContentText() || '{}')
  };
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function buildQuerySql_(configParams, dateRange, isSchemaProbe) {
  var mode = String(configParams.queryMode || 'table');
  var sql;

  if (mode === 'sql') {
    sql = String(configParams.customSql || '').trim();
    if (!sql) {
      throwUserError_('Custom Governed SQL is required when Query Mode is set to Custom SQL.');
    }
    if (sql.charAt(sql.length - 1) === ';') {
      sql = sql.slice(0, -1).trim();
    }
    if (WRITE_STMT_RE.test(sql)) {
      throwUserError_('Only read-only SELECT and DESCRIBE queries are permitted by this connector.');
    }
    var startDate = (dateRange && dateRange.startDate) || '1970-01-01';
    var endDate = (dateRange && dateRange.endDate) || '2099-12-31';
    sql = sql.replace(/\{\{START_DATE\}\}/g, startDate).replace(/\{\{END_DATE\}\}/g, endDate);
    if (isSchemaProbe) {
      return 'SELECT * FROM (' + sql + ') _ls_probe LIMIT 0';
    }
    return sql;
  }

  var tableName = requireTableName_(configParams);
  return isSchemaProbe ? 'SELECT * FROM ' + tableName + ' LIMIT 0' : 'SELECT * FROM ' + tableName;
}

function requireTableName_(configParams) {
  var tableName = String(configParams.tableName || '').trim();
  if (!tableName) {
    throwUserError_('View or Table Name is required when Query Mode is set to View / Table.');
  }
  if (!/^[A-Za-z0-9_.`]+$/.test(tableName)) {
    throwUserError_('View or Table Name contains invalid characters.');
  }
  return tableName;
}

function normalizeBaseUrl_(raw) {
  var url = String(raw || '').trim().replace(/\/+$/, '');
  if (!/^https:\/\//i.test(url)) {
    return '';
  }
  return url;
}

function parseRowLimit_(raw) {
  var n = parseInt(String(raw || DEFAULT_ROW_LIMIT), 10);
  if (isNaN(n) || n <= 0) {
    return DEFAULT_ROW_LIMIT;
  }
  return Math.min(n, 1000000);
}

function sanitizeFieldId_(name) {
  var cleaned = String(name || 'col').replace(/[^A-Za-z0-9_]/g, '_');
  if (/^[0-9]/.test(cleaned)) {
    cleaned = 'f_' + cleaned;
  }
  return cleaned;
}

function getStoredCredentials_() {
  var props = PropertiesService.getUserProperties();
  var baseUrl = props.getProperty(PROP_BASE_URL);
  var username = props.getProperty(PROP_USERNAME);
  var password = props.getProperty(PROP_PASSWORD);
  if (!baseUrl || !username || !password) {
    return null;
  }
  return { baseUrl: baseUrl, username: username, password: password };
}

function cacheSession_(token, orgId) {
  var cache = CacheService.getUserCache();
  cache.put(CACHE_TOKEN_KEY, String(token), CACHE_TTL_SECONDS);
  cache.put(CACHE_ORG_KEY, String(orgId), CACHE_TTL_SECONDS);
}

function getCachedSession_() {
  var cache = CacheService.getUserCache();
  var token = cache.get(CACHE_TOKEN_KEY);
  var orgId = cache.get(CACHE_ORG_KEY);
  if (!token) {
    return null;
  }
  return { token: token, orgId: orgId || '1' };
}

function clearCachedSession_() {
  var cache = CacheService.getUserCache();
  cache.remove(CACHE_TOKEN_KEY);
  cache.remove(CACHE_ORG_KEY);
}

function safeJsonParse_(text) {
  try {
    return JSON.parse(text);
  } catch (err) {
    return text;
  }
}

function extractSafeErrorMessage_(body, code) {
  var msg = 'HTTP ' + code;
  if (body && typeof body === 'object') {
    msg = body.message || body.msg || body.error || body.detail || msg;
  } else if (typeof body === 'string' && body.trim()) {
    msg = body.trim().slice(0, 300);
  }
  // Never leak JWTs or passwords in user-facing errors
  return String(msg)
    .replace(/eyJ[\w-]+\.[\w-]+\.[\w-]+/g, '<redacted>')
    .replace(/(password|secret|token)\s*[:=]\s*\S+/gi, '$1=<redacted>')
    .slice(0, 500);
}

function throwUserError_(message) {
  cc.newUserError().setText(message).throwException();
}
