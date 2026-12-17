// Author: Codex. Render untrusted mail fields as text only, including URLs.
window.jobInbox = (() => {
  const content = document.getElementById('inbox-content');
  const feedback = document.getElementById('inbox-feedback');
  const pageSize = 20;
  let settings, offset = 0, filter = '', sequence = 0;

  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    node.className = className;
    node.append(...children);
    return node;
  }
  const row = (...items) => el('div', 'ib-row', ...items);
  const stack = (...items) => el('div', 'ib-stack', ...items);
  const hint = text => el('p', 'text-sm text-dim', text);
  const feedbackText = text => { feedback.textContent = text; };
  function button(text, action, primary = false) {
    const btn = el('button', primary ? 'btn btn-primary' : 'btn btn-ghost', text);
    btn.onclick = async () => {
      btn.disabled = true;
      feedbackText('');
      try { await action(); }
      catch (err) { feedbackText(err.message); feedback.scrollIntoView({block:'nearest'}); }
      finally { btn.disabled = false; }
    };
    return btn;
  }
  function input(label, type, value = '') {
    const field = el('input', '');
    field.type = type;
    field.value = value;
    field.setAttribute('aria-label', label);
    return field;
  }

  async function request(path, body) {
    const opts = body === undefined ? {} : {
      method: 'POST', headers: {'Content-Type':'application/json','X-Job-Inbox':'1'},
      body: JSON.stringify(body)
    };
    const response = await fetch('/api/job-inbox' + path, opts);
    if (response.status === 401) { location.assign('/auth/login'); return; }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Unable to complete this request. Please try again.');
    return data;
  }

  async function change(path, body = {}, confirmation = '') {
    if (confirmation && !confirm(confirmation)) return;
    await request(path, body);
    offset = 0;
    await open();
  }

  function setup() {
    const s = settings;
    const intro = hint('Forward job alerts and recruiter messages from a verified address. No mailbox connection required. This preview accepts synthetic test messages only.');
    if (!s.address) return el('section','card',intro,
      button('Enable Job Inbox', () => change('/enable'), true));
    const address = input('Your private forwarding address','text',s.address);
    address.readOnly = true;
    const copy = button('Copy address', async () => {
      try { await navigator.clipboard.writeText(s.address); feedbackText('Address copied.'); }
      catch { address.select(); feedbackText('Select Copy to copy the highlighted address.'); }
    });
    const verifyEmail = input('Your sending email','email');
    verifyEmail.placeholder = 'tester@example.test';
    const code = input('Verification code','text');
    code.autocomplete = 'one-time-code';
    code.placeholder = 'Verification code';
    const sendCode = button('Send verification code', async () => {
      if (!verifyEmail.value || !verifyEmail.reportValidity()) throw Error('Enter your email address.');
      await request('/senders/verify', {email:verifyEmail.value.trim()});
      feedbackText('Use the code from the synthetic test harness. No email was sent.');
      code.focus();
    });
    const verify = button('Verify sender', () => {
      if (!verifyEmail.value || !code.value.trim()) throw Error('Enter your email and the verification code.');
      return change('/senders/confirm', {email:verifyEmail.value.trim(),token:code.value.trim()});
    }, true);
    const auto = input('Automatically import clear matches','checkbox');
    auto.checked = s.auto_import;
    const controls = el('details','',
      el('summary','','Verified senders and preferences'),
      ...s.senders.map(email => row(email,button('Remove', () =>
        change('/senders/remove',{email},'Stop accepting messages from this address?')))),
      row(verifyEmail,sendCode), row(code,verify),
      row(el('label','',auto,'Automatically import clear matches'),
        button('Save preference', () => change('/settings',{auto_import:auto.checked}))),
      hint('Leave unchecked to review every job. Inbox jobs are not automatically scored.'),
      row(button(s.active?'Pause':'Resume', () => change(s.active?'/pause':'/enable')),
        button('Replace address', () => change('/rotate',{},'Your old address will stop working immediately. Replace it?'))),
      hint(`Daily limits: ${s.limits.messages} messages and ${s.limits.imports} imports. Up to ${s.limits.candidates} jobs per message.`));
    controls.open = !s.senders.length || !s.active;
    return el('section','card',row(el('strong','','Private forwarding address'),
      el('span','ib-status',s.active?'Active':'Paused')),address,row(copy),
      hint(s.address.endsWith('.invalid') ? 'Test inbox only. This address cannot receive real mail. Use synthetic messages, then refresh Messages.' : 'Verify your sending address below. Forward one job alert from that account, then refresh Messages. Keep this address private.'),
      controls);
  }

  function explain(code) {
    const reasons = {
      search_paused: 'Resume your job search in Settings before importing.',
      import_limit: 'You reached your daily import limit. Try again tomorrow.',
      unknown_template: 'We could not identify individual jobs. Try forwarding a single posting or pasting its description.',
      review_required: 'Check the job details before importing.',
      message_limit: 'You reached your daily message limit.',
      candidate_limit: 'This message contains too many jobs. Forward a smaller group.',
      attempt_limit: 'Processing stopped after repeated failures.',
      temporary_failure: 'Processing failed. Try again later.'
    };
    return Object.hasOwn(reasons, code) ? reasons[code] : (code || '').replaceAll('_',' ');
  }

  function history(data) {
    const selected = new Set();
    const choices = el('select','');
    choices.setAttribute('aria-label','Filter messages');
    for (const value of ['', 'queued','processing','review','imported','duplicates','no_jobs','expired','blocked','junk','failed']) {
      choices.add(new Option(value.replaceAll('_',' ') || 'All statuses',value));
    }
    choices.value = filter;
    choices.onchange = () => { filter = choices.value; offset = 0; open(); };
    const remove = button('Delete selected', () => {
      if (!selected.size) throw Error('Select one or more messages.');
      return change('/messages/bulk-delete',{ids:[...selected]},'Delete selected inbox messages? Imported jobs and original emails will remain.');
    });
    const list = el('section','card',row(el('h2','',`Messages (${data.total})`),choices,
      button('Refresh',open),remove));
    if (!data.messages.length) list.append(hint('No messages here yet.'));
    for (const m of data.messages) {
      const timestamp = new Date(m.created*1000).toLocaleString();
      const check = input('Select message from '+timestamp,'checkbox');
      check.onchange = () => check.checked ? selected.add(m.id) : selected.delete(m.id);
      const reason = explain(m.reason);
      list.append(el('article','ib-item',
        row(el('label','',check,m.sender || 'Private sender'),el('span','ib-status',m.state.replaceAll('_',' '))),
        hint(timestamp + (reason?' · '+reason:'')),
        row(`${m.imported} imported · ${m.duplicates} duplicates · ${m.review} to review`,
          button('Open message',() => detail(m.id)))));
    }
    const paging = row();
    if (offset) paging.append(button('Previous',() => {offset -= pageSize; return open();}));
    if (offset + pageSize < data.total) paging.append(button('Next',() => {offset += pageSize; return open();}));
    list.append(paging);
    return list;
  }

  async function detail(id) {
    const token = ++sequence;
    const path = '/messages/'+encodeURIComponent(id);
    const m = await request(path);
    if (sequence !== token) return;
    const choices = [];
    const card = el('section','card',row(button('← Messages',open),el('strong','',m.sender || 'Message'),
      el('span','ib-status',m.state.replaceAll('_',' '))));
    if (m.reason) card.append(hint(explain(m.reason)));
    for (const c of m.candidates) {
      const article = el('article','ib-item',row(el('strong','',c.source || 'Job'),c.state));
      if (c.state === 'review') {
        const check = input('Select job','checkbox');
        const title = input('Job title','text',c.title || '');
        const company = input('Employer','text',c.company || '');
        article.append(el('label','',check,'Select job'),row(el('label','','Job title',title),el('label','','Employer',company)));
        choices.push({id:c.id,check,title,company});
      } else article.append(el('p','',[c.title,c.company].filter(Boolean).join(' · ')));
      if (c.url) article.append(hint(c.url));
      if (c.description) article.append(el('details','',el('summary','','View text'),el('pre','',c.description)));
      if (!c.complete) article.append(hint('Description needed. Open the imported job and choose Paste JD to add the full posting.'));
      if (c.job_id) article.append(button('Open job',() => showDetail(c.job_id)));
      card.append(article);
    }
    const actions = row();
    if (choices.length) actions.append(button('Import selected',async () => {
      const candidates = choices.filter(i=>i.check.checked).map(i=>({
        id:i.id,title:i.title.value.trim(),company:i.company.value.trim()
      }));
      if (!candidates.length || candidates.some(c=>!c.title || !c.company))
        throw Error('Select jobs and enter a title and employer for each one.');
      await request(path+'/import',{candidates});
      await detail(id);
    },true));
    if (m.state === 'failed' && m.reason === 'temporary_failure') actions.append(button('Retry',() => change(path+'/retry')));
    if (m.state === 'review') actions.append(button('Mark as junk',() => change(path+'/junk',{},'Discard this message as junk?')));
    card.append(actions);
    content.replaceChildren(card);
    card.scrollIntoView({block:'start'});
  }

  async function open() {
    const token = ++sequence;
    feedbackText('Loading Job Inbox…');
    try {
      const s = await request('/settings');
      const data = s.address && await request(`/messages?offset=${offset}&limit=${pageSize}&state=${encodeURIComponent(filter)}`);
      if (sequence !== token) return;
      settings = s;
      const page = stack(setup());
      if (data) page.append(history(data));
      content.replaceChildren(page);
      feedbackText('');
    } catch (error) {
      if (sequence !== token) return;
      content.replaceChildren(button('Try again',open));
      feedbackText(error.message);
    }
  }
  request('/settings').then(s => {
    if (!s) return;
    settings = s;
    document.querySelectorAll('[data-inbox-entry]').forEach(node => node.hidden = false);
  }).catch(() => {}); // Optional feature. Disabled accounts use the existing intake paths.
  return {open, get available(){ return !!settings; }};
})();
