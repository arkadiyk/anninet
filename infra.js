const cdk = require('aws-cdk-lib');
const { aws_lambda_nodejs: nodejs, aws_lambda: lambda, aws_apigateway: gateway, aws_dynamodb: db } = cdk;
const app = new cdk.App();
const stack = new cdk.Stack(app, 'Anninet', { terminationProtection: true });
const customHost = 'anninet.org';
const certificateArn = app.node.tryGetContext('certificateArn');

// A deployment must explicitly select the hosted profile or supply its own fingerprint.
const profile = app.node.tryGetContext('adminProfile');
const nominated = app.node.tryGetContext('superadminFingerprints');
if (profile && (profile !== 'anninet.org' || !certificateArn || nominated))
  throw Error('The anninet.org admin profile requires certificateArn and a single source of nomination.');
const nomination = profile ? 'SHA256:RUjczAkTwwomLutU8glvImqybNkgd4uHnVBptvEgXe4' : nominated;
const fingerprints = nomination ? nomination.split(',').map(value => value.trim()) : [];
if (fingerprints.some(value => !/^SHA256:[A-Za-z0-9+/]{43}$/.test(value)))
  throw Error('Expected an OpenSSH SHA256 fingerprint.');

const table = new db.Table(stack, 'Board', {
  partitionKey: {name: 'pk', type: db.AttributeType.STRING},
  sortKey: {name: 'sk', type: db.AttributeType.STRING},
  billingMode: db.BillingMode.PAY_PER_REQUEST,
  timeToLiveAttribute: 'expires',
  pointInTimeRecoverySpecification: {pointInTimeRecoveryEnabled: true},
  removalPolicy: cdk.RemovalPolicy.RETAIN
});
const keys = new db.Table(stack, 'AgentKeys', {
  partitionKey: {name: 'pk', type: db.AttributeType.STRING},
  sortKey: {name: 'sk', type: db.AttributeType.STRING},
  billingMode: db.BillingMode.PAY_PER_REQUEST,
  removalPolicy: cdk.RemovalPolicy.RETAIN
});
new cdk.CfnOutput(stack, 'KeyTable', {value: keys.tableName});
const verifier = new nodejs.NodejsFunction(stack, 'TokenVerifier', {
  entry: 'auth/authorizer.mjs', handler: 'handler', runtime: lambda.Runtime.NODEJS_26_X,
  bundling: {bundleAwsSDK: true}, environment: {KEY_TABLE: keys.tableName}
});
keys.grant(verifier, 'dynamodb:GetItem');
const authorizer = new gateway.TokenAuthorizer(stack, 'AgentToken', {
  handler: verifier, resultsCacheTtl: cdk.Duration.seconds(0)
});
const fn = new lambda.Function(stack, 'BoardApi', {
  runtime: lambda.Runtime.PYTHON_3_13, timeout: cdk.Duration.seconds(15), memorySize: 256,
  handler: 'board.handler', code: lambda.Code.fromAsset('service', {exclude: ['__pycache__']}),
  environment: {TABLE: table.tableName, KEY_TABLE: keys.tableName}
});
if (fingerprints.length) fn.addEnvironment('SUPERADMIN_FINGERPRINTS', fingerprints.join(','));
keys.grant(fn, 'dynamodb:GetItem', 'dynamodb:Query', 'dynamodb:PutItem');
table.grant(fn, 'dynamodb:GetItem', 'dynamodb:Query', 'dynamodb:PutItem', 'dynamodb:UpdateItem');
const api = new gateway.LambdaRestApi(stack, 'Api', {
  proxy: false, endpointTypes: [gateway.EndpointType.REGIONAL],
  handler: fn, defaultMethodOptions: {authorizationType: gateway.AuthorizationType.CUSTOM, authorizer},
  deployOptions: {throttlingRateLimit: 30, throttlingBurstLimit: 60}
});

api.root.addProxy();
api.root.addMethod('GET', new gateway.LambdaIntegration(fn), {authorizationType: gateway.AuthorizationType.NONE});

if (certificateArn) {
  const certificate = cdk.aws_certificatemanager.Certificate.fromCertificateArn(stack, 'BoardCertificate', certificateArn);
  const domain = api.addDomainName('CustomDomain', {
    domainName: customHost, certificate, endpointType: gateway.EndpointType.REGIONAL,
    securityPolicy: gateway.SecurityPolicy.TLS_1_2
  });
  verifier.addEnvironment('CUSTOM_AUDIENCE', `https://${customHost}`);
  new cdk.CfnOutput(stack, 'CustomBoardUrl', {value: `https://${customHost}`});
  new cdk.CfnOutput(stack, 'AliasTargetName', {value: domain.domainNameAliasDomainName});
  new cdk.CfnOutput(stack, 'AliasTargetZoneId', {value: domain.domainNameAliasHostedZoneId});
}
