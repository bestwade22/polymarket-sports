# AWS Console setup (one-time)

Region for everything below: **ap-east-1** (Hong Kong) — the same region as
`polymarket-trader`, because Polymarket restricts some regions and Hong Kong
is not on its blocked or close-only list.

Replace placeholders:

| Placeholder | Your value |
|-------------|------------|
| `ACCOUNT_ID` | AWS account ID (12 digits) |
| `OWNER` | GitHub username or org (`bestwade22`) |
| `REPO` | Repository name (`polymarket-sports`) |

Policy JSON files live in [`infrastructure/iam/`](../infrastructure/iam/).

**They are already filled in with the real values for this account.** Copy
them verbatim - do not retype them, and do not leave `ACCOUNT_ID` / `OWNER`
in place:

| Placeholder | Value for this account |
|-------------|------------------------|
| `ACCOUNT_ID` | `830430162436` |
| `OWNER` | `bestwade22` |
| `REPO` | `polymarket-sports` |

---

## Why the secret is reused

`polymarket-sports` reads its credentials from AWS Secrets Manager at
startup, using the `SECRETS_ARN` environment variable.

There are two ways to wire that up:

| Approach | `BOT_SECRET_ARN` | Where the key lives |
|----------|------------------|---------------------|
| Own secret (default) | unset | GitHub Actions secrets -> CloudFormation parameters -> `polymarket-sports/bot` |
| **Reuse (recommended)** | set to the existing secret ARN | The `polymarket-trader` secret, unchanged |

**The reuse path is recommended.** The wallet private key never has to be
pasted into GitHub, there is only one copy to keep in sync, and rotating
the key means editing one secret instead of two plus the Actions secrets.

Both paths read the same environment variable names, so the code does not
change between them.

---

## Step 1 — GitHub OIDC identity provider

1. AWS Console -> **IAM** -> **Identity providers** -> **Add provider**
2. **Provider type:** OpenID Connect
3. **Provider URL:** `https://token.actions.githubusercontent.com`
4. Click **Get thumbprint** (auto-fills)
5. **Audience:** `sts.amazonaws.com`
6. **Add provider**

If `token.actions.githubusercontent.com` already exists (it does, for
`polymarket-trader`), skip this step.

---

## Step 2 — Deploy IAM role (trust policy)

A **separate role** is used for this repo, so a failure in one bot cannot
break the other's deploy, and the trust policy can be scoped to a single
repository.

1. IAM -> **Roles** -> **Create role**
2. **Trusted entity type:** Web identity
3. **Identity provider:** `token.actions.githubusercontent.com`
4. **Audience:** `sts.amazonaws.com`
5. Skip permission policies for now -> **Next**
6. **Role name:** `github-polymarket-sports-deploy`
7. Create role, then open it -> **Trust relationships** -> **Edit trust policy**
8. Replace the JSON with
   [`github-deploy-trust.json`](../infrastructure/iam/github-deploy-trust.json),
   substituting:
   - `ACCOUNT_ID` -> your account ID
   - `OWNER/polymarket-sports` -> e.g. `bestwade22/polymarket-sports`

   The `sub` condition is scoped to `refs/heads/main` on this one repo.
   If you later push from another branch or a fork, add those subjects
   here too.

9. **Update policy**

Copy the role ARN (you need it for GitHub):

```
arn:aws:iam::ACCOUNT_ID:role/github-polymarket-sports-deploy
```

---

## Step 3 — Deploy IAM role (permissions policy)

1. Open role `github-polymarket-sports-deploy` -> **Permissions** ->
   **Add permissions** -> **Create inline policy**
2. **JSON** tab -> paste contents of
   [`github-deploy-policy.json`](../infrastructure/iam/github-deploy-policy.json)
3. **Review policy** -> name: `github-polymarket-sports-deploy-policy` ->
   **Create policy**

> **The deploy re-applies this policy itself.** The workflow runs a
> "Sync the deploy role's own permissions" step before `sam deploy`, which
> calls `aws iam put-role-policy` with the contents of this file. The role
> already holds `iam:PutRolePolicy` on `*`, so it can update its own
> permissions. This means a change to the policy file reaches the live role
> on the next deploy — no manual console step.
>
> The first run still needs the policy pasted in by hand, because until
> the role has `iam:PutRolePolicy` it cannot sync itself. If a deploy
> fails with `AccessDenied` for a service the policy file already covers,
> the role in AWS is out of date and the console step above needs
> repeating.

This policy is the `polymarket-trader` one plus the permissions this stack
needs and that stack does not:

| Extra | Why |
|-------|-----|
| `ec2:*` (VPC, subnet, IGW, route table, security group) | The Fargate listener needs a VPC with public subnets |
| `ecs:*` | The ECS cluster, service and task definition |
| `sqs:*` | The trade queue and its dead-letter queue |
| `dynamodb:*` | The `SportsBotState` table |
| `events:*` | The EventBridge rules that trigger the scheduled Lambdas |
| `cloudfront:*` | The dashboard distribution, OAC, origin request policy and the static cache policy |
| `apigateway:GET/POST/PUT/PATCH/DELETE` | The dashboard REST API — `execute-api:*` only covers invoking the API, not creating it |
| `lambda:CreateEventSourceMapping` | The SQS → trade worker event source mapping |
| `execute-api:*` | The dashboard API |
| `logs:PutRetentionPolicy` | The listener log group's 30-day retention |
| `s3:GetBucketWebsite` / `s3:PutBucketWebsite` | The dashboard bucket's static site config |

Actions often missing on a minimal policy:

- `s3:TagResource` — SAM bootstrap tags the artifact bucket
- `s3:DeleteBucket` — rollback/cleanup if deploy fails
- `cloudformation:ListStacks` — SAM CLI health checks
- `iam:PassRole` — SAM passes the Lambda/ECS execution roles to the services
- `iam:CreateServiceLinkedRole` — ECS creates `AWSServiceRoleForECS` on the
  first `CreateCluster` call. Without it the cluster fails with *"Unable to
  assume the service linked role"*. The only three valid service-linked-role
  actions are `CreateServiceLinkedRole`, `DeleteServiceLinkedRole` and
  `GetServiceLinkedRoleDeletionStatus` — there is no `ListServiceLinkedRoles`
  (the closest real action is `ListServiceLinkedRoleInstances`), and the
  console rejects the entire policy if any action does not exist.

  The action also needs an `iam:AWSServiceName` condition, otherwise AWS
  denies the call even though the action is allowed on `Resource: "*"`.
  That is what the separate `CreateECSServiceLinkedRole` statement in the
  policy does:

  ```json
  {
    "Sid": "CreateECSServiceLinkedRole",
    "Effect": "Allow",
    "Action": "iam:CreateServiceLinkedRole",
    "Resource": "*",
    "Condition": {
      "StringEquals": {
        "iam:AWSServiceName": ["ecs.amazonaws.com", "..."]
      }
    }
  }
  ```

  If an earlier deploy failed partway through creating the SLR, the role is
  left in the `FAILED` state and every later `CreateCluster` keeps failing
  with the same message. The workflow deletes a `FAILED` SLR before it
  deploys.
- `lambda:CreateEventSourceMapping` — the trade worker's SQS event source
  mapping. Without it CloudFormation fails with *"not authorized to perform:
  lambda:CreateEventSourceMapping on resource: ...event-source-mapping:\*"*.
- `apigateway:POST` — creating the dashboard REST API. `execute-api:*` only
  covers *calling* an API, not creating one, so the API Gateway statement
  needs the `apigateway:` verb prefix as well.
- `sqs:CreateQueue` — the trade queue and DLQ
- `dynamodb:CreateTable` — the state table
- `events:PutRule` / `events:PutTargets` — the Lambda schedule rules
- `ec2:DescribeAvailabilityZones` — the template resolves the subnet AZs with
  `!GetAZs ""`, which is an API call. Without it the subnet creation is
  denied and the whole stack rolls back with
  *"AccessDenied. User doesn't have permission to call
  ec2:DescribeAvailabilityZones"*. The ECS service then needs
  `ec2:DescribeNetworkInterfaces` and `ecs:DescribeCapacityProviders` for
  its `awsvpc` network attachments and its Fargate capacity provider
  strategy.

### Service prefixes that are easy to get wrong

The console validates every action against the Service Authorization
Reference and rejects the whole policy if one is unknown. Two prefixes are
commonly mis-typed:

| Service | Correct prefix | Common mistake |
|---------|----------------|----------------|
| API Gateway | `apigateway:` (GET/POST/PUT/PATCH/DELETE) | `apigateway:OPTIONS` / `apigateway:HEAD` — API Gateway only has the five HTTP verbs. `execute-api:` is a separate service prefix that covers *calling* an API, not creating one. |
| CloudFront | `cloudfront:` | `cloudfront:DescribeDistribution` — there is no such action. The read side is `GetDistribution` / `GetDistributionConfig`. |

---

## Step 4 — GitHub repository variables (before first deploy)

GitHub repo -> **Settings** -> **Secrets and variables** -> **Actions** ->
**Variables**:

| Variable | Value | Required |
|----------|-------|----------|
| `AWS_REGION` | `ap-east-1` | optional (this is the default) |
| `AWS_DEPLOY_ROLE_ARN` | `arn:aws:iam::ACCOUNT_ID:role/github-polymarket-sports-deploy` | **yes** |
| `BOT_SECRET_ARN` | the existing secret ARN (see step 5) | optional, but recommended |

**No repository secrets are needed** when `BOT_SECRET_ARN` is set. If you
leave it unset instead, the stack creates its own secret and you must add
these Actions secrets: `CLOB_PRIVATE_KEY`, `DEPOSIT_WALLET_ADDRESS`,
`API_NINJAS_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.

---

## Step 5 — The secret to read

The secret must contain these keys:

```json
{
  "PRIVATE_KEY": "0x...",
  "DEPOSIT_WALLET_ADDRESS": "0x...",
  "API_NINJAS_KEY": "...",
  "TELEGRAM_BOT_TOKEN": "...",
  "TELEGRAM_CHAT_ID": "..."
}
```

`SIGNATURE_TYPE` is optional (defaults to `1` for the Polymarket proxy wallet;
use `3` for a POLY_1271 deposit wallet), and `DRY_RUN` is optional
(the deploy passes `false` unless you change it). Extra keys — such as the
`GITHUB_PAT` in the `polymarket-trader` secret — are ignored.

The `polymarket-trader` secret already has all of these. To find its ARN:

1. AWS Console -> **Secrets Manager** -> open the secret
2. Copy the ARN from the secret detail page, or:
   ```
   CloudFormation -> stack polymarket-trader -> Outputs -> TraderSecretArn
   ```

---

## Step 6 — First deploy

**Actions** -> **Deploy NBA Polymarket Bot** -> **Run workflow** (or push to
`main`).

SAM will create:

- Bootstrap stack `aws-sam-cli-managed-default` (S3 artifact bucket)
- Application stack `polymarket-sports` (Lambdas, ECS, CloudFront, S3, IAM)

The deploy is safe to run repeatedly — `sam deploy` with
`--no-fail-on-empty-changeset` does nothing when nothing changed.

### SAM CLI flags

`sam deploy` is invoked with `--resolve-s3` and `--resolve-image-repos`.
Both are required by this template and are also recorded in
`infrastructure/samconfig.toml`:

- `--resolve-s3` — SAM needs an S3 bucket to stage the deployment. Without
  it, the deploy aborts with *"S3 Bucket not specified, use --s3-bucket to
  specify a bucket name, or use --resolve-s3 to create a managed default
  bucket"*. SAM reuses the account's managed bucket
  (`aws-sam-cli-managed-default-samclisourcebucket-*`), which already exists
  from the `polymarket-trader` bootstrap stack.
- `--resolve-image-repos` — every function uses `PackageType: Image`, so SAM
  must be told how images are resolved. The images themselves are built and
  pushed to ECR by the workflow's own buildx/QEMU step; the `ImageUri` /
  `ImageTag` parameters carry the resulting URI to CloudFormation.

### If the stack failed and rolled back (ROLLBACK_COMPLETE)

A stack whose creation failed and rolled back is stuck in
`ROLLBACK_COMPLETE` and **cannot be updated**. The next deploy fails with:

```
An error occurred (ValidationError) when calling the CreateChangeSet
operation: Stack:arn:aws:cloudformation:...:stack/polymarket-sports/...
is in ROLLBACK_COMPLETE state and can not be updated.
```

The workflow handles this automatically: before deploying it checks the stack
status, and if it is `ROLLBACK_COMPLETE` it deletes the stack, waits for the
delete to finish, and then deploys a fresh one. The failed stack's resources
were already rolled back, so deleting it orphans nothing.

If you need to do it by hand (AWS Console -> **CloudFormation** -> select
`polymarket-sports` -> **Delete**), or to check what went wrong first:

1. **CloudFormation** -> stack `polymarket-sports` -> **Events** tab -> find
   the first `CREATE_FAILED` resource. That is the root cause; the rest are
   "Resource creation cancelled" casualties.
2. Fix the cause — usually a missing IAM permission on the deploy role
   (see the permissions table above).
3. Delete the stack.
4. Re-run **Deploy NBA Polymarket Bot**.

### If the stack failed with "Provided Arn is not in correct format"

This is the EventBridge Scheduler target ARN, and it fails the whole stack
because `ScaleUpSchedule` / `ScaleDownSchedule` cannot be created:

```
CREATE_FAILED AWS::Scheduler::Schedule ScaleUpSchedule
  "Invalid request provided: Parameter
   arn:aws:ecs:ap-east-1:830430162436:service/.../... is not valid.
   Reason: Provided Arn is not in correct format."
```

EventBridge Scheduler reaches an API through a **universal target**, where
the target ARN names the *API action to call*, not the resource to call it
on:

```
arn:aws:scheduler:::aws-sdk:ecs:updateService
```

Passing the ECS service's own ARN (`arn:aws:ecs:...:service/<cluster>/<service>`)
is rejected. Two details matter:

- The action name is camelCase — `updateService`, not `UpdateService`.
- The `Input` keys are PascalCase, matching the ECS API shape:
  `{"Cluster":"...","Service":"...","DesiredCount":1}`. Lowercase keys are
  accepted at creation time but fail on every invocation.

The same rule applies to the one-shot window schedules that the daily fetch
creates at runtime (`src/trade/scaler.py`), so both paths must use the
universal-target form.

### If the bootstrap stack failed (ROLLBACK_FAILED)

Clean up in the console **before** re-running deploy:

1. **S3** -> bucket `aws-sam-cli-managed-default-samclisourcebucket-*` -> empty -> **Delete**
2. **CloudFormation** -> stack `aws-sam-cli-managed-default` -> **Delete**
3. Confirm step 3's policy includes `s3:TagResource` and `s3:DeleteBucket`
4. Re-run **Deploy NBA Polymarket Bot**

The workflow's own `Diagnose CloudFormation failure` step prints the stack
status and the last 20 stack events, which is usually enough on its own.

---

## Troubleshooting OIDC: "Not authorized to perform sts:AssumeRoleWithWebIdentity"

This error means GitHub issued a web identity token, but AWS refused to let
it become a session. It is **not** a permissions-policy problem — the
permissions policy is not consulted during role assumption. Only the **trust
policy** is.

Two workflow steps diagnose it, and both run even when the deploy fails:

| Step | What it does |
|------|--------------|
| **Diagnose OIDC trust policy** | Runs [`scripts/diagnose_oidc.py`](../scripts/diagnose_oidc.py), which reads the role's trust policy as AWS actually stores it, decodes the OIDC token, and compares the two. It names the exact condition that failed. |
| **Probe STS AssumeRoleWithWebIdentity** | Calls STS directly, so the log shows STS's own error message rather than the action's generic wrapper. |

The diagnostic script prints a verdict like:

```
VERDICT: the trust policy does not authorise this token.

1. The trusted principal still contains a placeholder:
        arn:aws:iam::ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com
    >>> Replace ACCOUNT_ID with 830430162436 before applying the trust policy.

2. The trust policy's sub condition does not match the token's subject.
        token     : repo:bestwade22/polymarket-sports:ref:refs/heads/main
        condition : ['repo:OWNER/polymarket-sports:ref:refs/heads/main']
    >>> Put the token subject above into the trust policy verbatim.
```

You can run the same check locally once the role exists:

```
python3 scripts/diagnose_oidc.py arn:aws:iam::830430162436:role/github-polymarket-sports-deploy
```

### The subject format GitHub now issues

GitHub's `sub` claim has two formats. Repositories **created after
July 15, 2026** get an immutable default subject that embeds the numeric
owner and repository ids:

```
repo:bestwade22@31284603/polymarket-sports@1469031647:ref:refs/heads/main
```

Older repositories keep the previous format:

```
repo:bestwade22/polymarket-trader:ref:refs/heads/main
```

`polymarket-sports` was created on 2026-11-23, so it gets the numeric-id
form. `polymarket-trader` was created on 2026-06-26, so it keeps the old
form — **its trust policy is unaffected and its deploys continue to work.**

A `sub` condition written in the wrong form never matches, and the
difference is easy to overlook because both look like the same repository.

The trust policy here uses a wildcard:

```
repo:bestwade22*polymarket-sports*:ref:refs/heads/main
```

which matches the numeric-id form and the older form alike, while still
rejecting other repositories and other branches.

The usual causes, in order of likelihood:

1. **Placeholders left in the trust policy.** `ACCOUNT_ID` and `OWNER` are
   placeholders. A trust policy still containing
   `arn:aws:iam::ACCOUNT_ID:oidc-provider/...` or
   `repo:OWNER/polymarket-sports:...` never matches anything. Copy
   [`github-deploy-trust.json`](../infrastructure/iam/github-deploy-trust.json)
   as-is — it already has the real values.

2. **The console wizard dropped the repository segment.** When a role is
   created through the Web identity wizard, AWS can generate
   `repo:bestwade22:ref:refs/heads/main` — no `/polymarket-sports`. The
   real subject includes the repo name, so it never matches. Always
   overwrite the wizard's policy with the JSON file.

3. **The role does not exist.** STS returns the same generic message for a
   missing role as for a bad trust policy, so it cannot tell you which.
   Check IAM -> Roles for `github-polymarket-sports-deploy`.

4. **The provider ARN does not match.** The `Principal.Federated` must be
   `arn:aws:iam::830430162436:oidc-provider/token.actions.githubusercontent.com`
   — the account ID must match the one in the role ARN. The provider must
   already exist under IAM -> Identity providers (it does, for
   `polymarket-trader`).

5. **The variable is set at the wrong level.** For a personal account,
   `github.com/settings/variables/actions` applies to *every* repository
   including `polymarket-trader`. Set it on the repository instead:
   `github.com/bestwade22/polymarket-sports/settings/variables/actions`.

---

## Step 7 — Verify

### CloudFormation

**CloudFormation** -> **Stacks** -> `polymarket-sports` -> status
**CREATE_COMPLETE** (or **UPDATE_COMPLETE**).

Outputs:

| Output | Use |
|--------|-----|
| `BotSecretArn` | confirm which secret the bot reads |
| `DashboardUrl` | the dashboard URL |
| `DashboardApiUrl` | the dashboard API, if you want it directly |
| `StateTableName` | DynamoDB table |
| `TradeQueueUrl` | the trade queue |

### Lambda

**Lambda** -> **Functions**: `polymarket-sports` stack, five functions:

| Function | Schedule |
|----------|----------|
| `FetchDailyFunction` | daily |
| `SnapshotPriceFunction` | every 5 minutes |
| `TradeWorkerFunction` | SQS event |
| `ScaleListenerFunction` | every 5 minutes |
| `DashboardApiFunction` | API Gateway |

### Manual smoke test

Invoke `FetchDailyFunction` from the console and check the log group. It
should report the games it matched against Polymarket. If it reports zero
games, `API_NINJAS_KEY` is not reaching the function.

### Telegram

The bot posts to Telegram from the Lambdas, so the messages arrive while
your laptop is off. `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` must be
present in the secret. If nothing arrives, check the function's log for
`Telegram fetch notification failed`.

---

## Step 8 — Going live

`DRY_RUN` is `false` in the deploy, so real orders are placed. To go back
to paper trading, set `"DRY_RUN": "true"` **in the secret** — no redeploy
needed. Keep it on paper whenever you want to validate a change without
real money: holding a losing position to resolution is a 100% loss on
that share.
