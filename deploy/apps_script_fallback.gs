/**
 * apps_script_fallback.gs - zero-card FALLBACK for the 24/7 sender, for the weekend the Google Cloud card check does not go through.
 *
 * WHAT THIS IS NOT. Apps Script cannot run the Python system. It cannot run scripts/national_autopilot.py, the pre-send gate (live DNS / brokerage / REO
 * checks), the state gate, the cold-mail pacing, the Touch-2 bumps or the reply engine. It does not send a single cold e-mail. Cold outreach from the
 * Mac stays stopped while the Mac is closed; this script only keeps you informed and keeps the replies from going cold.
 *
 * WHAT IT DOES (all inside your own Google account, no card, no server):
 *   (a) every 10 minutes: finds new replies in your Gmail INBOX on threads that carry the label DEAL-OUT (the script puts it on your outbound deal
 *       e-mails, found with DEAL_SENT_QUERY below) or that come from an address on the CONTACTS sheet, classifies them with a keyword pass, and
 *       e-mails YOU (and only you) "[DEAL-REPLY] <street>". An opt-out reply adds the sender to the DO_NOT_CONTACT sheet.
 *   (b) optional, off by default (AI_ENABLED): asks the Anthropic Messages API to write a DRAFT reply into Gmail Drafts. NOTHING IS EVER SENT BY THIS
 *       SCRIPT TO ANYONE BUT YOU: there is no code path that sends a draft. A hard daily USD cap is tracked in Script Properties and every call
 *       reserves its worst case before it is made (the same method as engine/anthropic_client.py). The reply text goes to Anthropic with e-mail
 *       addresses, phone numbers and links removed; the Mac's own reply engine never calls a model, so switching this on is a deliberate difference.
 *   (c) a 6:45 PM digest to you: replies by kind, threads still waiting on you, AI spend today.
 *
 * RULES BUILT IN
 *   - It never writes to an address on DO_NOT_CONTACT (an address, or "@domain.com" for a whole company) and creates no draft for it.
 *   - A draft never contains a "$" amount; a draft on a thread whose CONTACTS type is BUYER never contains a street address either.
 *   - The only sendEmail call in this file is sendToOperator_(), and its recipient is hard-wired to your own address.
 *
 * QUOTAS (Google's published limits; they change, check https://developers.google.com/apps-script/guides/services/quotas before relying on them):
 *   - consumer Gmail account: about 100 recipients per day through GmailApp (Workspace: about 1,500); this script keeps ALERT_LIMIT_PER_DAY alerts
 *     + the digest under that, and it counts every alert in Script Properties;
 *   - about 6 minutes per execution; about 90 minutes of total trigger runtime per day on a consumer account;
 *   - time-driven triggers: at most 20 per script, and the shortest repeat is one minute (this script uses every 10 minutes and one daily);
 *   - UrlFetch: about 20,000 calls per day on a consumer account (this script makes at most a few dozen).
 *   A time-driven trigger can fire several minutes late; do not treat 10 minutes as exact.
 *
 * SETUP (about 10 minutes, no card):
 *   1. https://script.google.com -> New project (sign in as the Gmail account the deals come to). Paste this file. Project Settings: time zone
 *      America/New_York.
 *   2. Optional sheet: create a Google Sheet, Extensions -> Apps Script, and paste this file THERE instead; the sheets CONTACTS and DO_NOT_CONTACT are
 *      then created for you. (A standalone project still works: it makes a spreadsheet called "Deal desk fallback" in your Drive.)
 *   3. Run setup() once and approve the permissions (Gmail, Sheets, external requests, triggers). Open Executions to see the log.
 *   4. Adjust DEAL_SENT_QUERY to match the subject lines your sender really uses; paste your stop-list into DO_NOT_CONTACT (one address per row, column A).
 *   5. Only for drafts: Project Settings -> Script Properties -> add ANTHROPIC_API_KEY (the key lives ONLY there, never in this file), then set
 *      AI_ENABLED to true below. Leave DAILY_USD_CAP small.
 *   6. Run pollReplies() once by hand. To stop everything: run teardown().
 */

const CONFIG = {
  LABEL_OUT: 'DEAL-OUT',
  SHEET_CONTACTS: 'CONTACTS',            // A: e-mail, B: type (AGENT | BUYER | PARTNER), C: street key (optional, the house the contact is about)
  SHEET_DNC: 'DO_NOT_CONTACT',           // A: e-mail address, or @domain.com for a whole company
  // Which of YOUR sent mails are deal e-mails. EDIT THIS to match your sender's subject lines; a query that is too wide labels personal mail too.
  DEAL_SENT_QUERY: 'in:sent newer_than:14d (subject:"available" OR subject:"still available" OR subject:"offer")',
  REPLY_WINDOW: 'newer_than:3d',
  MAX_THREADS_PER_RUN: 30,
  MAX_CONTACT_QUERY: 40,
  ALERT_LIMIT_PER_DAY: 60,               // alert e-mails to yourself per day (the digest has its own reserve)
  DIGEST_HOUR: 18,
  DIGEST_MINUTE: 45,
  AI_ENABLED: false,
  MODEL_FAST: 'claude-haiku-5-5',
  MODEL_STRONG: 'claude-sonnet-5-5',
  MAX_OUTPUT_TOKENS: 350,
  DAILY_USD_CAP: 1.5,                    // hard cap on API spend per Eastern day, worst case reserved before every call
  API_URL: 'https://api.anthropic.com/v1/messages',
  API_VERSION: '2023-06-01',
  CHARS_PER_TOKEN: 1.5,                  // reserves slightly more than the ~1.6 measured on real text
  DRAFT_KINDS: ['AVAILABLE', 'ASK', 'PRICE', 'OTHER'],
};

// USD per million tokens: [input, output, cache write]. Same table as engine/anthropic_client.py (check the Anthropic pricing page before relying on it).
const PRICES = {
  'claude-haiku-5-5': [0.10, 0.50, 0.125],
  'claude-sonnet-5-5': [2.00, 10.00, 2.50],
};

const SYSTEM_PROMPT = [
  'You write a short, plain reply for a real estate investor who is a private buyer, not a licensed agent. Write 2 or 3 short sentences.',
  'Rules: no dollar amounts or numbers of any kind, no street addresses, no promises of proof of funds or a partner, no pressure, no em-dashes, no markdown, no bullet points.',
  'Do not offer, accept or counter a price. Answer only what the other person asked, then ask one useful question (availability, condition, or what the seller needs).',
  'Return only the body text of the reply, with no greeting line and no signature.',
].join(' ');

const KIND_RULES = [
  // order matters: the first match wins
  ['OPT_OUT', /\b(unsubscribe|remove me|do not contact|don'?t contact|stop (e-?mailing|contacting|sending)|no more (e-?mails?|messages)|take me off|cease)\b/i],
  ['BOUNCE', /\b(delivery status notification|undeliverable|mail delivery (failed|subsystem)|address not found|message not delivered)\b/i],
  ['UNDER_CONTRACT', /\b(under contract|in contract|pending|sold|off the market|accepted (an )?offer|attorney review)\b/i],
  ['POF', /\b(proof of funds|pof|show (me )?funds|funding)\b/i],
  ['NO', /\b(not interested|no thanks|no thank you|will not consider|won'?t consider|pass on)\b/i],
  ['PRICE', /\$\s?\d|\b\d{3},\d{3}\b|\b(counter|asking|list price|best and final|highest and best|bottom line|net)\b/i],
  ['AVAILABLE', /\b(still available|is available|yes[,.!]? (it|the)|available)\b/i],
  ['ASK', /\?/],
];
const AUTO_REPLY_SUBJECT = /^(automatic reply|auto-?reply|out of office|autoreply)/i;
const STREET_SUFFIX = '(?:st|street|ave|avenue|rd|road|dr|drive|ln|lane|ct|court|blvd|boulevard|pl|place|ter|terrace|way|pkwy|hwy|cir)';
const STREET_RE = new RegExp('\\b\\d{1,6}\\s+(?:[NSEW]\\.?\\s+)?[A-Za-z0-9.\'-]+(?:\\s+[A-Za-z0-9.\'-]+){0,3}?\\s+' + STREET_SUFFIX + '\\b\\.?', 'i');

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// small helpers (pure: no Google services; they are what the logic below is built from)
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function etDay_(date) { return Utilities.formatDate(date || new Date(), 'America/New_York', 'yyyyMMdd'); }
function props_() { return PropertiesService.getScriptProperties(); }

function extractAddress_(from) {
  const m = String(from || '').match(/<([^>]+)>/);
  return (m ? m[1] : String(from || '')).trim().toLowerCase();
}

function domainOf_(address) { const i = address.lastIndexOf('@'); return i < 0 ? '' : address.slice(i); }

function classify_(text) {
  const t = String(text || '');
  for (const [kind, re] of KIND_RULES) { if (re.test(t)) return kind; }
  return 'OTHER';
}

function stripQuoted_(body) {
  const lines = String(body || '').split(/\r?\n/);
  const out = [];
  for (const line of lines) {
    if (/^\s*>/.test(line)) continue;
    if (/^\s*On .+ wrote:\s*$/i.test(line) || /^-{2,}\s*Original Message/i.test(line) || (/^From:\s.+/i.test(line) && out.length)) break;
    if (/^\s*Sent from my (iPhone|iPad|Android)/i.test(line)) break;
    out.push(line);
  }
  return out.join('\n').trim().slice(0, 4000);
}

function firstLines_(text, n) { return String(text || '').split(/\r?\n/).filter(function (l) { return l.trim(); }).slice(0, n).join('\n'); }

function streetOf_(subject, body) {
  const m = String(subject || '').match(STREET_RE) || String(body || '').match(STREET_RE);
  return m ? m[0].replace(/\.$/, '') : String(subject || '(no subject)').replace(/^(re|fwd?):\s*/i, '').slice(0, 60);
}

// what may leave the account toward the model: no addresses, phone numbers or links
function redact_(text) {
  return String(text || '')
    .replace(/[\w.+-]+@[\w-]+(\.[\w-]+)+/g, '[email]')
    .replace(/\+?\d[\d\s().-]{8,}\d/g, '[phone]')
    .replace(/https?:\/\/\S+/g, '[link]');
}

// a draft is refused (never saved) when it breaks a rule: returns '' when fine, else the reason
function draftProblem_(body, contactType) {
  const t = String(body || '');
  if (!t.trim()) return 'empty';
  if (/\$/.test(t)) return 'contains a dollar amount';
  if (/[—–]/.test(t)) return 'contains a dash that reads as machine text';
  if (t.split(/\s+/).length > 110) return 'too long';
  if (String(contactType || '').toUpperCase() === 'BUYER' && STREET_RE.test(t)) return 'contains a street address (buyer thread)';
  return '';
}

function worstCase_(model, inputChars, maxTokens) {
  const p = PRICES[model];
  if (!p) throw new Error('no price on file for ' + model + ': refusing to spend blind');
  const estIn = Math.floor(inputChars / CONFIG.CHARS_PER_TOKEN) + 500;
  return (estIn * Math.max(p[0], p[2]) + maxTokens * p[1]) / 1e6;
}

function actualCost_(model, usage) {
  const p = PRICES[model];
  const inp = Number(usage.input_tokens || 0), out = Number(usage.output_tokens || 0);
  const cr = Number(usage.cache_read_input_tokens || 0), cw = Number(usage.cache_creation_input_tokens || 0);
  return (inp * p[0] + out * p[1] + cr * p[0] * 0.2 + cw * p[2]) / 1e6;
}

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// sheets: CONTACTS and DO_NOT_CONTACT
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function spreadsheet_() {
  const bound = SpreadsheetApp.getActiveSpreadsheet();
  if (bound) return bound;
  const id = props_().getProperty('SHEET_ID');
  if (id) { try { return SpreadsheetApp.openById(id); } catch (e) { /* recreate below */ } }
  const created = SpreadsheetApp.create('Deal desk fallback');
  props_().setProperty('SHEET_ID', created.getId());
  return created;
}

function sheet_(name, header) {
  const ss = spreadsheet_();
  let sh = ss.getSheetByName(name);
  if (!sh) { sh = ss.insertSheet(name); sh.appendRow(header); }
  return sh;
}

function readColumn_(name, header) {
  const sh = sheet_(name, header);
  const last = sh.getLastRow();
  return last < 2 ? [] : sh.getRange(2, 1, last - 1, header.length).getValues();
}

function dncSet_() {
  return readColumn_(CONFIG.SHEET_DNC, ['address']).map(function (r) { return String(r[0]).trim().toLowerCase(); }).filter(String);
}

function isStopListed_(address, dnc) {
  const a = String(address || '').toLowerCase();
  return dnc.indexOf(a) >= 0 || dnc.indexOf(domainOf_(a)) >= 0;
}

function contactsMap_() {
  const map = {};
  readColumn_(CONFIG.SHEET_CONTACTS, ['email', 'type', 'street']).forEach(function (r) {
    const e = String(r[0]).trim().toLowerCase();
    if (e) map[e] = { type: String(r[1] || 'AGENT').toUpperCase(), street: String(r[2] || '') };
  });
  return map;
}

function addToStopList_(address) {
  const sh = sheet_(CONFIG.SHEET_DNC, ['address']);
  if (dncSet_().indexOf(address) < 0) sh.appendRow([address]);
}

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// the ONLY outbound mail: to yourself
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function operator_() { return Session.getEffectiveUser().getEmail(); }

function sendToOperator_(subject, body, isDigest) {
  const to = operator_();
  if (!to) throw new Error('cannot read your own address');
  const key = 'ALERTS_' + etDay_();
  const sent = Number(props_().getProperty(key) || 0);
  if (!isDigest && sent >= CONFIG.ALERT_LIMIT_PER_DAY) return false;     // stay far under the ~100 recipients / day Gmail quota
  GmailApp.sendEmail(to, subject, body);
  props_().setProperty(key, String(sent + 1));
  return true;
}

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// labels, triggers
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function outLabel_() { return GmailApp.getUserLabelByName(CONFIG.LABEL_OUT) || GmailApp.createLabel(CONFIG.LABEL_OUT); }

function labelOutboundDeals_() {
  const label = outLabel_();
  const threads = GmailApp.search(CONFIG.DEAL_SENT_QUERY + ' -label:"' + CONFIG.LABEL_OUT + '"', 0, 100);
  if (threads.length) label.addToThreads(threads);
  return threads.length;
}

function setup() {
  outLabel_();
  sheet_(CONFIG.SHEET_CONTACTS, ['email', 'type', 'street']);
  sheet_(CONFIG.SHEET_DNC, ['address']);
  teardown_(false);
  ScriptApp.newTrigger('pollReplies').timeBased().everyMinutes(10).create();
  ScriptApp.newTrigger('sendDigest').timeBased().atHour(CONFIG.DIGEST_HOUR).nearMinute(CONFIG.DIGEST_MINUTE).everyDays(1).create();
  Logger.log('Triggers installed: pollReplies every 10 minutes, sendDigest daily near %s:%s. Operator address: %s', CONFIG.DIGEST_HOUR, CONFIG.DIGEST_MINUTE, operator_());
}

function teardown() { teardown_(true); }
function teardown_(log) {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (['pollReplies', 'sendDigest'].indexOf(t.getHandlerFunction()) >= 0) ScriptApp.deleteTrigger(t);
  });
  if (log) Logger.log('All triggers removed.');
}

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// (a) replies -> alerts
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function loadProcessed_() { try { return JSON.parse(props_().getProperty('PROCESSED') || '[]'); } catch (e) { return []; } }
function saveProcessed_(ids) { props_().setProperty('PROCESSED', JSON.stringify(ids.slice(-400))); }

function candidateThreads_(contacts) {
  const seen = {}, out = [];
  function take(list) { list.forEach(function (t) { if (!seen[t.getId()]) { seen[t.getId()] = 1; out.push(t); } }); }
  take(GmailApp.search('label:"' + CONFIG.LABEL_OUT + '" in:inbox ' + CONFIG.REPLY_WINDOW, 0, CONFIG.MAX_THREADS_PER_RUN));
  const addrs = Object.keys(contacts).slice(0, CONFIG.MAX_CONTACT_QUERY);
  if (addrs.length) take(GmailApp.search('in:inbox ' + CONFIG.REPLY_WINDOW + ' from:(' + addrs.join(' OR ') + ')', 0, CONFIG.MAX_THREADS_PER_RUN));
  return out.slice(0, CONFIG.MAX_THREADS_PER_RUN);
}

function pollReplies() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(20000)) return;                                       // a previous run is still going
  try {
    labelOutboundDeals_();
    const me = operator_().toLowerCase();
    const contacts = contactsMap_();
    const dnc = dncSet_();
    const processed = loadProcessed_();
    const started = Date.now();
    candidateThreads_(contacts).forEach(function (thread) {
      if (Date.now() - started > 4.5 * 60 * 1000) return;                 // stay inside the 6-minute execution limit
      const msgs = thread.getMessages();
      const last = msgs[msgs.length - 1];
      const id = last.getId();
      const from = extractAddress_(last.getFrom());
      if (from === me || processed.indexOf(id) >= 0) return;
      processed.push(id);
      const subject = last.getSubject();
      if (AUTO_REPLY_SUBJECT.test(subject)) return;
      const body = stripQuoted_(last.getPlainBody());
      let kind = /mailer-daemon|postmaster/.test(from) ? 'BOUNCE' : classify_(subject + '\n' + body);
      const street = streetOf_(subject, body);
      if (kind === 'OPT_OUT' && from) addToStopList_(from);
      let draftNote = '';
      if (CONFIG.AI_ENABLED && CONFIG.DRAFT_KINDS.indexOf(kind) >= 0 && !isStopListed_(from, dnc)) {
        draftNote = maybeDraft_(thread, body, kind, (contacts[from] || {}).type);
      }
      sendToOperator_('[DEAL-REPLY] ' + street,
        'Kind: ' + kind + '\nFrom: ' + from + (contacts[from] ? ' (' + contacts[from].type + ')' : '') +
        (isStopListed_(from, dnc) ? '\nON THE STOP LIST: do not reply.' : '') +
        (kind === 'OPT_OUT' ? '\nAdded to DO_NOT_CONTACT.' : '') +
        '\n\n' + firstLines_(body, 3) + '\n\n' + thread.getPermalink() + (draftNote ? '\n\n' + draftNote : ''), false);
      bump_('KIND_' + etDay_() + '_' + kind);
    });
    saveProcessed_(processed);
  } finally {
    lock.releaseLock();
  }
}

function bump_(key) { props_().setProperty(key, String(Number(props_().getProperty(key) || 0) + 1)); }

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// (b) optional AI draft (never sent)
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function spentToday_() { return Number(props_().getProperty('SPEND_' + etDay_()) || 0); }

// reserve the worst case BEFORE the call; returns false when it would cross the daily cap
function reserve_(worst) {
  const lock = LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    const key = 'SPEND_' + etDay_();
    const now = Number(props_().getProperty(key) || 0);
    if (now + worst > CONFIG.DAILY_USD_CAP) return false;
    props_().setProperty(key, String(now + worst));
    return true;
  } finally { lock.releaseLock(); }
}

function settle_(worst, actual) {                                        // actual = null releases the reservation
  const lock = LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    const key = 'SPEND_' + etDay_();
    const now = Number(props_().getProperty(key) || 0);
    props_().setProperty(key, String(Math.max(0, now - worst + (actual === null ? 0 : actual))));
  } finally { lock.releaseLock(); }
}

function maybeDraft_(thread, replyText, kind, contactType) {
  const key = props_().getProperty('ANTHROPIC_API_KEY');
  if (!key) return 'Draft skipped: no ANTHROPIC_API_KEY in Script Properties.';
  const model = (kind === 'PRICE' || replyText.length > 800) ? CONFIG.MODEL_STRONG : CONFIG.MODEL_FAST;
  const userText = 'The other person wrote:\n\n' + redact_(replyText).slice(0, 1500) + '\n\nWrite the reply body.';
  const worst = worstCase_(model, SYSTEM_PROMPT.length + userText.length, CONFIG.MAX_OUTPUT_TOKENS);
  if (!reserve_(worst)) return 'Draft skipped: daily AI cap of $' + CONFIG.DAILY_USD_CAP.toFixed(2) + ' reached.';
  let resp;
  try {
    resp = UrlFetchApp.fetch(CONFIG.API_URL, {
      method: 'post', contentType: 'application/json', muteHttpExceptions: true,
      headers: { 'x-api-key': key, 'anthropic-version': CONFIG.API_VERSION },
      payload: JSON.stringify({ model: model, max_tokens: CONFIG.MAX_OUTPUT_TOKENS, system: SYSTEM_PROMPT, messages: [{ role: 'user', content: userText }] }),
    });
  } catch (e) {
    settle_(worst, worst);                                              // the request may have been processed: book the reservation
    return 'Draft failed: ' + String(e).slice(0, 80);
  }
  if (resp.getResponseCode() !== 200) {
    settle_(worst, null);                                               // refused before processing: release
    return 'Draft failed: HTTP ' + resp.getResponseCode();
  }
  const data = JSON.parse(resp.getContentText());
  settle_(worst, actualCost_(model, data.usage || {}));
  if (data.stop_reason === 'refusal' || data.stop_reason === 'max_tokens') return 'Draft skipped: the model stopped with ' + data.stop_reason + '.';
  const text = (data.content || []).filter(function (b) { return b.type === 'text'; }).map(function (b) { return b.text; }).join('').trim();
  const problem = draftProblem_(text, contactType);
  if (problem) return 'Draft refused by the guard: ' + problem + '.';
  thread.createDraftReply(text);                                        // a DRAFT: you read it, edit it and press Send yourself
  return 'A draft reply is waiting in Gmail Drafts (' + model + ', AI spend today $' + spentToday_().toFixed(3) + ' of $' + CONFIG.DAILY_USD_CAP.toFixed(2) + ').';
}

// ---------------------------------------------------------------------------------------------------------------------------------------------------
// (c) 6:45 PM digest
// ---------------------------------------------------------------------------------------------------------------------------------------------------
function sendDigest() {
  const me = operator_().toLowerCase();
  const day = etDay_();
  const kinds = ['OPT_OUT', 'BOUNCE', 'UNDER_CONTRACT', 'POF', 'NO', 'PRICE', 'AVAILABLE', 'ASK', 'OTHER'];
  const counts = kinds.map(function (k) { return k + ': ' + Number(props_().getProperty('KIND_' + day + '_' + k) || 0); }).join(', ');
  const waiting = [];
  GmailApp.search('label:"' + CONFIG.LABEL_OUT + '" in:inbox newer_than:7d', 0, 40).forEach(function (t) {
    const msgs = t.getMessages(), last = msgs[msgs.length - 1];
    if (extractAddress_(last.getFrom()) !== me) waiting.push('- ' + streetOf_(last.getSubject(), '') + '  (' + domainOf_(extractAddress_(last.getFrom())) + ')  ' + t.getPermalink());
  });
  sendToOperator_('[DEAL-DIGEST] ' + day,
    'Replies seen today by kind: ' + counts + '\n\nThreads still waiting on you (' + waiting.length + '):\n' + (waiting.join('\n') || '(none)') +
    '\n\nAI draft spend today: $' + spentToday_().toFixed(3) + ' of $' + CONFIG.DAILY_USD_CAP.toFixed(2) + (CONFIG.AI_ENABLED ? '' : ' (AI drafts are off)') +
    '\nAlert e-mails sent to you today: ' + Number(props_().getProperty('ALERTS_' + day) || 0) + ' of ' + CONFIG.ALERT_LIMIT_PER_DAY +
    '\n\nThis fallback sends no cold e-mail. Cold outreach resumes when the sender is running again (VM or Mac).', true);
}
