import { readFile } from 'node:fs/promises';
import { parseStrictJson, verifyLiveOptionalPolicy } from './check-optional-generation-policy.mjs';
import { checkRepository } from './check-chatgpt-contract-alignment.mjs';

// Evidence only, no credentials, raw response bodies or arbitrary errors logged.
const known = new Set(['Invalid JSON size','Invalid JSON','Invalid JSON token','JSON nesting limit exceeded',
  'Duplicate JSON field','Invalid JSON object','Invalid JSON array','Expected JSON integer','Unexpected JSON suffix',
  'Invalid stable descriptor identity','Invalid stable generation selection','Invalid optional profile advertisement',
  'Invalid schema-2 qualified profile policy','Invalid qualified profile','Duplicate qualified profile',
  'Advertised optional profile lacks exact qualification','Canonical Control Plane response unavailable',
  'Control Plane response exceeds limit','Control Plane response body missing','Invalid Control Plane response body',
  'Invalid canonical Control Plane main identity','Control Plane verification deadline exceeded',
  'Control Plane main moved during verification']);
const codes = new Set(['ENOTFOUND','EAI_AGAIN','ECONNRESET','ETIMEDOUT','UND_ERR_CONNECT_TIMEOUT',
  'UND_ERR_SOCKET','UND_ERR_HEADERS_TIMEOUT','CERT_HAS_EXPIRED','UNABLE_TO_VERIFY_LEAF_SIGNATURE']);
try {
  const repository = await checkRepository();
  console.log('repository-aligned=' + repository.aligned);
  if (!repository.aligned) throw new Error('repository precheck');
  const descriptor = parseStrictJson(await readFile('chatgpt/current.json','utf8'), {integerOnly:true});
  let request = 0;
  const result = await verifyLiveOptionalPolicy(descriptor, {fetchImpl: async (url, options) => {
    const number = ++request;
    const response = await fetch(url, options);
    console.log(JSON.stringify({request:number,status:response.status,exactUrl:response.url === url,
      redirected:response.redirected,rateLimited:response.status===403 || response.status===429}));
    return response;
  }});
  console.log('qualified profiles=' + result.profiles.length);
} catch (e) {
  console.error('Diagnostic stage: ' + (known.has(e?.message) ? e.message : 'unexpected failure') +
    '; network code: ' + (codes.has(e?.cause?.code) ? e.cause.code : 'none'));
  process.exitCode=1;
}
