'use strict';
// Metadata only. One fixed read-only GraphQL query, no raw Issue bodies,
// arbitrary endpoints, mutations, credentials, or persistent cache.
const MAX_ISSUES=20;
const repositoryPattern=/^[a-z0-9_.-]{1,100}\/[a-z0-9_.-]{1,100}$/;
const issueNumber=n=>Number.isSafeInteger(n)&&n>0&&n<=2147483647;
const exactTime=v=>typeof v==='string'&&/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z$/.test(v)&&Number.isFinite(Date.parse(v));
const sameRepo=(r,repo)=>typeof r==='string'&&r.toLowerCase()===repo;
const titleText=t=>typeof t==='string'?t.replace(/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g,' ').slice(0,256):'';
function target(repo,issues){
  if(typeof repo!=='string'||!repositoryPattern.test(repo)||!Array.isArray(issues)||!issues.length||
     issues.length>MAX_ISSUES||!issues.every(issueNumber)||new Set(issues).size!==issues.length)throw Error('Invalid metadata selection');
  return {repo,issues:[...issues]};
}
// Only Issues the webview currently displays, and only ones in the authorized report.
function selection(report,displayed){
  if(report?.group!=='issue'||!repositoryPattern.test(report.repository??'')||!Array.isArray(displayed)||
     !displayed.length||displayed.length>MAX_ISSUES||new Set(displayed).size!==displayed.length)return null;
  const known=new Set(report.rows.filter(r=>r.repo===report.repository&&issueNumber(r.issue)).map(r=>r.issue));
  return displayed.every(n=>known.has(n))?target(report.repository,displayed):null;
}
function queryArgs(repo,issues){
  target(repo,issues);
  const [owner,name]=repo.split('/');
  const fields=issues.map(n=>`i${n}: issue(number:${n}) {
    number title state stateReason closedAt repository { nameWithOwner }
    timelineItems(last:1,itemTypes:[CLOSED_EVENT,REOPENED_EVENT]) { nodes {
      __typename ... on ClosedEvent { createdAt closer { __typename ... on PullRequest {
        number mergedAt baseRefName repository { nameWithOwner }
      } } }
    } }
  }`).join('\n');
  const query=`query IssueMetadata($owner:String!,$name:String!){repository(owner:$owner,name:$name){
    nameWithOwner isPrivate defaultBranchRef{name} ${fields}
  }}`;
  return ['api','graphql','--hostname','github.com','--method','POST','-f','query='+query,'-f','owner='+owner,'-f','name='+name];
}
function parse(raw,repo,issues){
  target(repo,issues);
  if(typeof raw!=='string'||Buffer.byteLength(raw)>256*1024)throw Error('Metadata unavailable');
  const data=JSON.parse(raw);
  // GraphQL can return partial data with errors; never present these as verified.
  if(data.errors?.length)throw Error('Metadata incomplete');
  const r=data.data?.repository,branch=r?.defaultBranchRef?.name;
  if(!r||r.isPrivate!==true||!sameRepo(r.nameWithOwner,repo)||typeof branch!=='string'||!branch.length)throw Error('Metadata scope unavailable');
  return issues.map(issue=>{
    const i=r['i'+issue],unknown={repository:repo,issue,title:null,state:'unknown',outcome:'unknown',closedAt:null};
    if(!i||i.number!==issue||!sameRepo(i.repository?.nameWithOwner,repo)||!['OPEN','CLOSED'].includes(i.state))return unknown;
    const result={...unknown,title:titleText(i.title)||null,state:i.state.toLowerCase(),outcome:i.state==='OPEN'?'open':'closed-unverified'};
    if(i.state!=='CLOSED'||!exactTime(i.closedAt))return result;
    result.closedAt=i.closedAt;
    const nodes=i.timelineItems?.nodes,event=Array.isArray(nodes)&&nodes.length===1?nodes[0]:null,p=event?.closer;
    if(i.stateReason==='COMPLETED'&&event?.__typename==='ClosedEvent'&&exactTime(event.createdAt)&&
      Date.parse(event.createdAt)===Date.parse(i.closedAt)&&p?.__typename==='PullRequest'&&issueNumber(p.number)&&
      exactTime(p.mergedAt)&&Date.parse(p.mergedAt)<=Date.parse(event.createdAt)&&
      p.baseRefName===branch&&sameRepo(p.repository?.nameWithOwner,repo)){
      result.outcome='verified-merged-close';result.pullRequest=p.number;
    }
    return result;
  });
}
async function fetchMetadata(execute,root,{repo,issues}){
  const result=await execute('gh',queryArgs(repo,issues),root,15000);
  if(!result?.ok)throw Error('GitHub metadata unavailable');
  return parse(result.value,repo,issues);
}
function issueUrl(repo,issue){target(repo,[issue]);return 'https://github.com/'+repo+'/issues/'+issue;}
module.exports={MAX_ISSUES,selection,queryArgs,parse,fetchMetadata,issueUrl};
