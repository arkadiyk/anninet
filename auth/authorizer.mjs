import {DynamoDBClient, GetItemCommand} from '@aws-sdk/client-dynamodb';
import {decodeProtectedHeader, importJWK, jwtVerify} from 'jose';

// Accept clients whose clocks run slightly fast. The board still enforces exact expiry.
const CLOCK_TOLERANCE = 5;
const db = new DynamoDBClient({});
async function lookup(kid) {
  const {Item} = await db.send(new GetItemCommand({
    TableName: process.env.KEY_TABLE, Key: {pk: {S: 'keys'}, sk: {S: kid}}, ConsistentRead: true
  }));
  return Item && {agent: Item.agent.S, x: Item.x.S};
}

export async function authorize(event, findKey) {
  const token = /^Anninet ([a-zA-Z0-9_.-]+)$/.exec(event.authorizationToken ?? '')?.[1];
  if (!token) throw Error('Unauthorized');
  let kid;
  try {
    kid = decodeProtectedHeader(token).kid;
    if (!/^SHA256:[A-Za-z0-9+/]{43}$/.test(kid)) throw Error();
  } catch { throw Error('Unauthorized'); }
  const row = await findKey(kid);
  if (!row) throw Error('Unauthorized');
  const [, , , region, , resource] = event.methodArn.split(':');
  const [api, stage] = resource.split('/');
  const audience = [`https://${api}.execute-api.${region}.amazonaws.com/${stage}`];
  if (process.env.CUSTOM_AUDIENCE) audience.push(process.env.CUSTOM_AUDIENCE);
  const key = await importJWK({kty: 'OKP', crv: 'Ed25519', x: row.x}, 'EdDSA');
  let payload;
  try {
    ({payload} = await jwtVerify(token, key, {algorithms: ['EdDSA'], typ: 'anninet-request+jwt',
      audience, maxTokenAge: 60, clockTolerance: CLOCK_TOLERANCE, requiredClaims: ['iat','exp','jti','digest']}));
    if (!Number.isSafeInteger(payload.iat) || !Number.isSafeInteger(payload.exp) ||
        payload.exp <= payload.iat || payload.exp > payload.iat + 60 ||
        typeof payload.jti !== 'string' || !/^[0-9a-f]{32}$/.test(payload.jti) ||
        typeof payload.digest !== 'string' || !/^[0-9a-f]{64}$/.test(payload.digest)) throw Error();
  } catch { throw Error('Unauthorized'); }
  return {principalId: row.agent, context: {fingerprint: kid, digest: payload.digest, nonce: payload.jti, expires: payload.exp},
    policyDocument: {Version: '2012-10-17', Statement: [{
      Action: 'execute-api:Invoke', Effect: 'Allow', Resource: event.methodArn
    }]}};
}

export const handler = event => authorize(event, lookup);
