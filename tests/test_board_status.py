"""Author: Codex. Exercise the board status UI with simulated search task responses."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js required for browser JS")
def test_board_status_skip_reasons():
    html = (Path(__file__).parents[1] / "static/index.html").read_text()
    status = html[html.index("function boardResultSummary("):html.index("function renderSearchResults(")]
    task = html.split("async function runBoardTask(", 1)[1].split("\n}", 1)[0]
    subprocess.run(["node"], check=True, input=status + "async function runBoardTask(" + task + "\n}" + r"""
const assert = require('node:assert/strict');
const el={style:{}}, document={getElementById:()=>el}, BOARD_LABELS={indeed:'Indeed'};
const _searchTasks=[],lastSearchResults=[],setTimeout=fn=>fn(),renderSearchResults=()=>{};
const esc=s=>s.replaceAll('<','&lt;');
let result;
const api=async path=>path.endsWith('/start')?{task_id:'id'}:{state:'done',result};
async function check(created,reasons,expected){
  result={created,skipped:reasons.map(reason=>({reason}))};
  await runBoardTask('indeed',{},{});
  assert.ok(el.innerHTML.includes(expected+' · '),el.innerHTML);
}
(async()=>{
  await check([],['work mode: onsite','work mode: onsite'],'0 imported, 2 filtered out by work arrangement');
  await check([{}],['duplicate','work mode: remote','job type mismatch','unknown'],
    '1 imported, 1 duplicate, 1 filtered out by work arrangement, 1 filtered out by job type, 1 skipped');
  await check([],['duplicate','duplicate'],'0 imported, 2 duplicates');
  await check([],[],'0 imported');
  for(const [error,expected] of [
    ['linkedin: 17 warning(s), e.g. response status code 429 (blocked; use a proxy)','limited requests'],
    ['google: no job data returned','usable job data'],
    ['zip_recruiter: response status code 307','usable job data'],
    ['<unsafe>','&lt;unsafe>']]){
    result={created:[{}],errors:[{error}]};
    await runBoardTask('indeed',{},{});
    assert.ok(el.innerHTML.includes(expected));
    assert.ok(el.innerHTML.includes('⚠')&&el.innerHTML.includes('1 imported'));
    assert.ok(!el.innerHTML.includes('proxy'));
  }
})().catch(err=>{console.error(err);process.exitCode=1});
""", text=True)
