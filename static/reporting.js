// Author: Codex. Admin-only reporting, with previews and no send action.
const betaReport = (() => {
  const byId = id => document.getElementById('report-' + id);
  const stage = byId('stage'), search = byId('query'), preview = byId('preview');
  const labels = {
    setup:'Setup incomplete',ready:'Profile or setup ready · no saved jobs',
    imported:'Jobs saved · no scores',scored:'Scored · no application recorded',
    documents:'Drafts · no application recorded',applied:'Application recorded',
    review:'Incomplete records',internal:'Excluded by default'
  };
  const canPreview = key => key && !['review','internal'].includes(key);
  const number = n => (n || 0).toLocaleString();
  const when = stamp => stamp ? new Date(stamp*1000).toLocaleString() : 'No record';
  const node = (tag,text,css) => {
    const el=document.createElement(tag);
    if(text!==undefined)el.textContent=text;
    if(css)el.className=css;
    return el;
  };
  let rows=[],generation=0;
  function metrics(parent, heading, pairs){
    const list=node('dl');
    for(const [name,value] of pairs)list.append(node('dt',name),node('dd',value));
    parent.append(node('h4',heading),list);
  }
  function saved(parent,a){
    metrics(parent,'Saved history including archives',[
      ['Jobs',number(a.jobs)],['Jobs with scores',number(a.scored)],
      ['Model scores including repeat scores',number(a.model_scores)],
      ['Jobs with a tailored résumé',number(a.tailored)],['Jobs with cover letters',number(a.letters)],
      ['Marked applied',number(a.applied)]]);
    if(a.unreadable)parent.append(node('p','Unreadable jobs skipped · '+a.unreadable));
  }
  function usage(parent,a){
    const items=[['scores','Scoring units'],['resumes','Tailored résumés'],['cover_letters','Cover letter sets']];
    metrics(parent,'Cumulative AI usage since tracking began',items.map(([k,label])=>[label,number(a['units_'+k])]));
    metrics(parent,'Used today by account time zone',items.map(([k,label])=>{
      const quota=a.usage?.[k];
      return [label,quota?quota.used+' / '+(quota.limit||'Unlimited'):number(a[k])];
    }));
  }
  async function showPreview(key){
    if(!canPreview(key))return;
    const dialog=byId('dialog'), frame=dialog.querySelector('iframe');
    frame.srcdoc='';
    byId('subject').textContent='Loading preview…';
    dialog.showModal();
    try{
      const message=await api('/api/admin/beta-insights/preview/'+key);
      if(!dialog.open)return;
      byId('subject').textContent=message.subject;
      frame.srcdoc=message.html;
    }catch{byId('subject').textContent='Preview unavailable.'}
  }
  function member(a){
    const details=node('details'), summary=node('summary');
    const who=node('span',a.name||a.email),status=node('span',labels[a.stage]);
    who.append(node('small',a.email),node('small',a.seen?'Last active · '+when(a.seen):'No visit recorded'));
    status.append(node('small',number(a.jobs)+' jobs · '+number(a.scored)+' scored · '+number(a.applied)+' applied'));
    summary.append(who,status);
    details.append(summary);
    details.addEventListener('toggle',()=>{
      if(!details.open||details.children.length>1)return;
      const box=node('div',undefined,'report-detail');
      metrics(box,'Account activity',[
        ['Registered',when(a.joined)],['Last sign-in',when(a.login)],['Last app activity',when(a.seen)],
        ['Last saved job added',when(a.latest)],['Active days · past 7 / 30',a.days7+' / '+a.days30],
        ['Setup',a.setup?'Complete':'Incomplete'],['Résumé on file',a.resume?'Yes':'No'],
        ['Feedback sent · 30 days',number(a.feedback)]]);
      saved(box,a);
      usage(box,a);
      if(canPreview(a.stage)){
        const button=node('button','Preview email for this stage','btn btn-ghost btn-sm');
        button.onclick=()=>showPreview(a.stage);
        box.append(button);
      }
      details.append(box);
    });
    return details;
  }
  function filter(){
    const term=search.value.trim().toLowerCase();
    const activity=byId('activity').value;
    const matched=a=>!activity||(activity==='unknown'?!a.seen:activity==='inactive'?a.seen&&!a.days30:a['days'+activity]>0);
    const visible=rows.filter(a=>matched(a)&&(!stage.value||stage.value===a.stage)&&
      (a.name+' '+a.email).toLowerCase().includes(term));
    preview.hidden=!canPreview(stage.value)||!visible.length;
    byId('match').textContent=visible.length+' of '+rows.length+' accounts · Select a tester for details. Email previews are unsent.';
    byId('members').replaceChildren(...visible.map(member));
  }
  function render({accounts:a,requests:r}){
    rows=a.members.sort((x,y)=>(y.seen||0)-(x.seen||0)||(y.latest||0)-(x.latest||0));
    const previous=stage.value;
    stage.replaceChildren(new Option('All stages',''));
    for(const [key,label] of Object.entries(labels)){
      const count=rows.filter(row=>row.stage===key).length;
      if(count)stage.add(new Option(label+' ('+count+')',key));
    }
    stage.value=previous;
    if(stage.selectedIndex<0)stage.selectedIndex=0;
    filter();
    const since=new Date(a.since*1000).toISOString().slice(0,10);
    byId('status').textContent='Local and linked accounts · '+a.excluded+' excluded · Tracking since '+since+' UTC. No record means no tracked event. Earlier visits are unknown.';
    const overview=byId('overview');
    overview.replaceChildren();
    for(const [label,value] of [['Accounts',a.registered],['Setup complete',a.setup],['Active · 7 days',a.active7],
      ['Active · 30 days',a.active30],['Scored a job',rows.filter(x=>x.model_scores).length],
      ['Marked applied',rows.filter(x=>x.applied).length]]){
      const card=node('div',undefined,'stat-card');
      card.append(node('div',number(value),'stat-value'),node('div',label,'stat-label'));
      overview.append(card);
    }
    const totals=byId('totals');
    totals.replaceChildren(node('b','All included accounts'));
    saved(totals,a);
    usage(totals,a);
    totals.append(node('p','Saved records can predate tracking and exclude deleted jobs. AI units include automated work and résumé parsing. Only app visits, sign-ins and submitted feedback count as active days.','text-sm text-dim'));
    const retention=byId('retention'),c=r.counts;
    retention.replaceChildren();
    const duration=r.median_seconds;
    metrics(retention,'All verified requests',[
      ['Awaiting review',number(c.verified)],['Waitlisted',number(c.waitlisted)],
      ['Approved',number(c.approved)],['Declined',number(c.declined)],
      ['Median time to approval',duration==null?'—':duration<60?'<1 min':number(Math.round(duration/60))+' min']]);
    const rate=n=>a.retention[n].eligible?a.retention[n].returned+' / '+a.retention[n].eligible:'—';
    metrics(retention,'Included accounts',[['With a résumé',number(a.resume)],['Feedback sent · 30 days',number(a.feedback)],
      ['Returned on day 7',rate(7)],['Returned on day 30',rate(30)]]);
    retention.append(node('p','Returns count registrations since tracking began that reached the specified day in the past 30 complete UTC days. A dash means no eligible accounts or approvals.','text-sm text-dim'));
  }
  async function load(){
    const request=++generation;
    byId('data').hidden=true;
    byId('status').textContent='Loading report…';
    try{
      const data=await api('/api/admin/beta-insights'+(byId('all').checked?'?include_all=true':''));
      if(request!==generation)return;
      render(data);
      byId('data').hidden=false;
    }catch{if(request===generation)byId('status').textContent='Reporting unavailable. Try refreshing.'}
  }
  search.oninput=filter;
  byId('activity').onchange=stage.onchange=filter;
  preview.onclick=()=>showPreview(stage.value);
  byId('refresh').onclick=byId('all').onchange=load;
  return {load};
})();
