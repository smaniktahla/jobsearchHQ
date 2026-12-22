/* Progressive enhancement for the config-driven public marketing site.
   All core copy, screenshots, tables, and FAQs render cleanly without JS. */

(function () {
  const THEME_KEY = 'jshq-theme';

  function resolveTheme(choice) {
    if (choice === 'light' || choice === 'dark') return choice;
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function applyTheme(choice) {
    const resolved = resolveTheme(choice);
    document.documentElement.setAttribute('data-theme', resolved);
    const btn = document.getElementById('theme-toggle');
    if (btn) {
      btn.setAttribute('aria-pressed', String(resolved === 'dark'));
      btn.setAttribute('aria-label', resolved === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
      btn.textContent = resolved === 'dark' ? '☀' : '☾';
    }
  }

  const saved = (() => {
    try { return localStorage.getItem(THEME_KEY) || 'system'; } catch { return 'system'; }
  })();
  applyTheme(saved);

  const themeBtn = document.getElementById('theme-toggle');
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const current = document.documentElement.getAttribute('data-theme') || 'light';
      const next = current === 'dark' ? 'light' : 'dark';
      try { localStorage.setItem(THEME_KEY, next); } catch {}
      applyTheme(next);
    });
  }

  // Mobile navigation drawer
  const menuBtn = document.getElementById('mobile-menu-btn');
  const mobileNav = document.getElementById('mobile-nav');
  if (menuBtn && mobileNav) {
    function setMobileNav(open, restoreFocus) {
      mobileNav.classList.toggle('open', open);
      mobileNav.hidden = !open;
      menuBtn.setAttribute('aria-expanded', String(open));
      menuBtn.setAttribute('aria-label', open ? 'Close menu' : 'Open menu');
      if (!open && restoreFocus) menuBtn.focus();
    }

    menuBtn.addEventListener('click', () => {
      setMobileNav(!mobileNav.classList.contains('open'), false);
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && mobileNav.classList.contains('open')) {
        setMobileNav(false, true);
      }
    });

    mobileNav.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', () => setMobileNav(false, false));
    });
  }

  // Accessible ARIA tabs for Product Tour
  const tablist = document.querySelector('[role="tablist"]');
  if (tablist) {
    const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
    const panels = tabs.map((t) => document.getElementById(t.getAttribute('aria-controls')));

    function activateTab(idx, moveFocus) {
      tabs.forEach((tab, i) => {
        const selected = i === idx;
        tab.setAttribute('aria-selected', String(selected));
        tab.tabIndex = selected ? 0 : -1;
        if (panels[i]) panels[i].hidden = !selected;
      });
      if (moveFocus) tabs[idx].focus();
    }

    tabs.forEach((tab, idx) => {
      tab.addEventListener('click', () => activateTab(idx, false));
      tab.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowRight') { e.preventDefault(); activateTab((idx + 1) % tabs.length, true); }
        else if (e.key === 'ArrowLeft') { e.preventDefault(); activateTab((idx - 1 + tabs.length) % tabs.length, true); }
        else if (e.key === 'Home') { e.preventDefault(); activateTab(0, true); }
        else if (e.key === 'End') { e.preventDefault(); activateTab(tabs.length - 1, true); }
      });
    });
  }

  // Interactive 10-Point Scoring Rubric explorer
  const rubricRoot = document.getElementById('rubric-sim');
  if (rubricRoot) {
    const skills = document.getElementById('r-skills');
    const scope = document.getElementById('r-scope');
    const pay = document.getElementById('r-pay');
    const gut = document.getElementById('r-gut');
    const outTotal = document.getElementById('r-total');
    const outVerdict = document.getElementById('r-verdict');
    const outHint = document.getElementById('r-hint');

    function updateRubric() {
      const s = Number(skills.value);
      const sc = Number(scope.value);
      const p = Number(pay.value);
      const g = Number(gut.value);
      const total = s + sc + p + g;
      document.getElementById('r-skills-val').textContent = s + ' / 4';
      document.getElementById('r-scope-val').textContent = sc + ' / 3';
      document.getElementById('r-pay-val').textContent = p + ' / 2';
      document.getElementById('r-gut-val').textContent = g + ' / 1';
      outTotal.textContent = total + ' / 10';
      outTotal.className = 'rubric-score-num ' + (total >= 8 ? 'score-high' : total >= 5 ? 'score-mid' : 'score-low');
      if (total >= 8) {
        outVerdict.textContent = 'Strong fit (8–10)';
        outHint.textContent = 'Stays in active tracking (default threshold 8), eligible for auto-doc generation & company research.';
      } else if (total >= 5) {
        outVerdict.textContent = 'Worth a look (5–7)';
        outHint.textContent = 'Meets minimum Ready-to-Apply score (>= 5) if you approve it; you can override the score manually anytime.';
      } else {
        outVerdict.textContent = 'Low fit (0–4)';
        outHint.textContent = 'Below the Ready-to-Apply floor; archived automatically after 3 days so your Tracker stays focused.';
      }
    }

    [skills, scope, pay, gut].forEach((el) => el && el.addEventListener('input', updateRubric));
    updateRubric();
  }

  // Interactive Multi-Pipeline Tracker filter preview
  const pipeFilterBtns = Array.from(document.querySelectorAll('[data-pipeline-filter]'));
  const pipeRows = Array.from(document.querySelectorAll('[data-pipeline-row]'));
  if (pipeFilterBtns.length && pipeRows.length) {
    pipeFilterBtns.forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.getAttribute('data-pipeline-filter');
        pipeFilterBtns.forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
        pipeRows.forEach((row) => {
          row.hidden = key !== 'all' && row.getAttribute('data-pipeline-row') !== key;
        });
      });
    });
  }

  // Copy Docker quick-start command
  const copyBtn = document.getElementById('copy-docker-btn');
  if (copyBtn) {
    copyBtn.addEventListener('click', async () => {
      const codeEl = document.getElementById('docker-quickstart-cmd');
      if (!codeEl) return;
      try {
        await navigator.clipboard.writeText(codeEl.textContent.trim());
        const prev = copyBtn.textContent;
        copyBtn.textContent = 'Copied';
        setTimeout(() => { copyBtn.textContent = prev; }, 1800);
      } catch {
        copyBtn.textContent = 'Select & copy above';
      }
    });
  }

  // Beta Access / Feedback form (static-safe with optional endpoint, mailto, and clipboard fallback)
  const betaForm = document.getElementById('beta-request-form');
  if (betaForm) {
    const statusBox = document.getElementById('beta-form-status');
    const copyReqBtn = document.getElementById('copy-beta-request');

    function buildPayload() {
      return {
        name: (document.getElementById('bf-name')?.value || '').trim(),
        email: (document.getElementById('bf-email')?.value || '').trim(),
        interest: document.getElementById('bf-interest')?.value || 'Hosted Private Beta',
        searchFocus: (document.getElementById('bf-focus')?.value || '').trim(),
        aiProvider: document.getElementById('bf-ai')?.value || 'Undecided',
        notes: (document.getElementById('bf-notes')?.value || '').trim(),
      };
    }

    function formatPlain(p) {
      return [
        'Request type: ' + p.interest,
        'Name: ' + (p.name || '(not provided)'),
        'Email: ' + (p.email || '(not provided)'),
        'Search tracks / role focus: ' + (p.searchFocus || '(not provided)'),
        'Preferred AI provider: ' + p.aiProvider,
        'Notes: ' + (p.notes || '(none)'),
      ].join('\n');
    }

    betaForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const payload = buildPayload();
      if (!payload.name || !payload.email) {
        statusBox.textContent = 'Please enter your name and email address.';
        statusBox.className = 'form-status show info';
        const firstMissing = !payload.name ? document.getElementById('bf-name') : document.getElementById('bf-email');
        if (firstMissing) firstMissing.focus();
        return;
      }

      const endpoint = (betaForm.getAttribute('data-endpoint') || '').trim();
      const targetEmail = (betaForm.getAttribute('data-mailto') || '').trim();
      const brandName = (betaForm.getAttribute('data-brand') || '').trim();

      if (endpoint) {
        try {
          const res = await fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          if (!res.ok) throw new Error('Request failed (' + res.status + ')');
          statusBox.textContent = 'Thank you. Your request has been received — we review private beta invites in small batches.';
          statusBox.className = 'form-status show ok';
          betaForm.reset();
          return;
        } catch {
          // Fall through to email draft so the user never loses their message.
        }
      }

      const prefix = brandName ? brandName + ' — ' + payload.interest : payload.interest;
      const subject = encodeURIComponent('[' + prefix + '] Access & Feedback Request');
      const body = encodeURIComponent(formatPlain(payload));
      statusBox.textContent = '';
      statusBox.append('Your email client is ready to send this request to ');
      const strongEmail = document.createElement('strong');
      strongEmail.textContent = targetEmail;
      statusBox.append(strongEmail, '. If nothing opened, copy the summary below or email us directly.');
      statusBox.className = 'form-status show ok';
      if (targetEmail) {
        window.location.href = 'mailto:' + targetEmail + '?subject=' + subject + '&body=' + body;
      }
    });

    if (copyReqBtn) {
      copyReqBtn.addEventListener('click', async () => {
        const text = formatPlain(buildPayload());
        try {
          await navigator.clipboard.writeText(text);
          statusBox.textContent = 'Copied request summary to your clipboard.';
          statusBox.className = 'form-status show info';
        } catch {
          statusBox.textContent = text;
          statusBox.className = 'form-status show info';
        }
      });
    }
  }
})();
