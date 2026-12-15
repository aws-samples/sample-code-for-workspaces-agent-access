# Quick start: AgentCore Harness + WorkSpaces Applications image builder

Deploys a WorkSpaces Applications image builder with agent access turned on, and an [Amazon Bedrock AgentCore Harness](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness.html) that drives it through the [agent access MCP server](https://docs.aws.amazon.com/appstream2/latest/developerguide/agent-access-mcp-server-endpoint.html). No agent code to host: the harness runs the agent loop, the MCP server provides the desktop tools, and (optionally) a small Lambda function behind an AgentCore Gateway lets the agent check and reboot its image builder, and create a streaming URL so you can watch it work.

```
InvokeHarness ──▶ AgentCore Harness ──SigV4 (execution role)──▶ agentaccess-mcp.<region>.api.aws/mcp ──▶ Image builder desktop
                        │          └──SigV4 (execution role)──▶ AgentCore Gateway ──▶ Lambda ──▶ image builder status/reboot/streaming URL
                  system prompt: agents/generic_cua/prompts/system_prompt.md
```

What `cdk deploy` creates:

| Resource | Notes |
|---|---|
| VPC with one public subnet, and a security group | Only when you don't pass `subnetId` and `securityGroupId`. The security group has **no inbound rules**: people and agents reach the builder through WorkSpaces Applications streaming and the agent access MCP server, never directly. Outbound is open for software downloads and AWS APIs. No NAT gateway. |
| S3 bucket for agent screenshots | Only when you don't pass `screenshotBucket`. Block Public Access on, SSE-S3 encryption, TLS required, and `s3:ListBucket` for the WorkSpaces Applications service principal from this account (the service checks the bucket when it creates the builder). **Retained** when you delete the stack, because it holds the record of the agent's work. |
| `AWS::AppStream::ImageBuilder` | Windows Server 2025 base image, latest WorkSpaces Applications agent, IMDSv1 off, default internet access, and `AgentAccessConfig` with computer vision, computer input, and MCP tool forwarding enabled, `VIEW_STOP` user control, and 1280×720 PNG screenshots uploaded to the bucket under `agentaccess/screenshots/`. |
| Lambda function and `AWS::BedrockAgentCore::Gateway` | Only when `imageBuilderStateTools` is `true` (the default). The [image builder state tools](#image-builder-state-tools). The gateway accepts only SigV4 (`AWS_IAM` authorizer) and has one Lambda target. The function is bundled with the AWS SDK pinned in [`image_builder_tools/requirements.txt`](image_builder_tools/requirements.txt), because the Lambda runtime's built-in SDK can be too old to report agent access. The function's role can start and stop (for reboot) and, with the streaming URL tool on, create streaming URLs for **only this image builder** (plus `DescribeImageBuilders`, which has no resource-level permissions). Function logs are kept for 30 days. |
| IAM execution role | Bedrock model invocation, harness runtime basics, `s3:PutObject` on the bucket's `agentaccess/screenshots/` prefix (the service uploads screenshots with the agent's credentials), `bedrock-agentcore:InvokeGateway` on the state tools gateway (when enabled), `appstream:CreateImageBuilderStreamingURL` on **this image builder** (agent access uses the agent's own permission to create the desktop session when it connects), and `agentaccess-mcp:*` scoped to **this image builder** and the allowed built-in users (by default it starts as `ADMINISTRATOR` and can switch to `TEST_USER`, never `TEMPLATE_USER`) |
| `AWS::BedrockAgentCore::Harness` | Generic CUA system prompt, plus [`prompts/desktop_session.md`](prompts/desktop_session.md) (close the desktop session when a task is finished) and, when the state tools are on, [`prompts/image_builder_state_tools.md`](prompts/image_builder_state_tools.md) and (with the streaming URL tool) [`prompts/streaming_url.md`](prompts/streaming_url.md); a `remote_mcp` tool with `outboundAuth.awsIam` and the image builder headers, an `agentcore_gateway` tool for the image builder state tools (when enabled), the `amazon-workspaces-agent-access` skill, `allowedTools: ["@workspaces", "@image_builder", "skills"]` (no shell or filesystem built-ins; `@image_builder` only when the state tools are enabled). Created after the image builder. |

## Prerequisites

- Python 3.10+, Node.js, and the AWS CDK CLI (`npm install -g aws-cdk`)
- Access to PyPI when you synthesize or deploy: CDK runs `pip` to bundle the state tools function's SDK (no Docker needed)
- A Region with both AgentCore Harness and agent access (for example `us-east-2`)
- The CDK environment bootstrapped: `cdk bootstrap aws://<account>/<region>`
- The `AmazonAppStreamServiceAccess` service role in the account (WorkSpaces Applications creates it when you choose **Get started** in its console)

## 1. Deploy

There is no default Region. Choose one that has both AgentCore Harness and agent access, and pass it to every `cdk` command (including `cdk destroy`) with `-c region=<region>`, or set `region` in `cdk.json`. Without it, synth stops with `Set the Region`. Exporting `AWS_REGION` points the AWS CLI commands in this guide at the same Region; export it again in each new shell.

```bash
export AWS_REGION=us-east-2   # your Region
cd harness_quickstart
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cdk deploy -c region="$AWS_REGION"
```

To use an existing network instead of a new VPC, pass both IDs. With default internet access on, the subnet must be public (a route to an internet gateway); otherwise give it a NAT gateway and set `-c defaultInternetAccess=false`.

```bash
cdk deploy -c region="$AWS_REGION" -c subnetId=subnet-xxxx -c securityGroupId=sg-xxxx
```

To store screenshots in a bucket you already have, pass `-c screenshotBucket=<name>`. It must be in the same account and Region, and its policy must grant `appstream.amazonaws.com` `s3:ListBucket` on it, scoped with `aws:SourceAccount`.

The image builder takes several minutes to reach `RUNNING`. Check it before the first task:

```bash
aws appstream describe-image-builders --names agent-access-quickstart-ib \
  --query 'ImageBuilders[0].{State:State,AgentAccess:AgentAccessConfig}'
```

Settings are CDK context values in `cdk.json`, which you can override with `-c key=value`:

| Key | Default | Purpose |
|---|---|---|
| `region` | _(empty, required)_ | Region for every resource. There is no default and no fallback to your AWS CLI profile's Region. |
| `imageBuilderName` | `agent-access-quickstart-ib` | The builder's name. Also sent as `x-amzn-agentaccess-workspaces-applications-image-builder-name` and used to scope IAM. Must not already exist. |
| `imageName` | `AppStream-WinServer2025-08-31-2026` | Base image. Agent access needs a Windows Server image (Linux image builders aren't supported). |
| `instanceType` | `stream.standard.medium` | Image builder instance type |
| `subnetId`, `securityGroupId` | _(empty)_ | Use an existing subnet and security group instead of creating a VPC. Set both or neither. |
| `availabilityZone` | _(empty)_ | Availability Zone for the new VPC's subnet. By default CDK picks the Region's first zone; set this if image builder creation reports an unsupported zone. |
| `defaultInternetAccess` | `true` | Default internet access for the builder (needs a public subnet) |
| `localUser` | `ADMINISTRATOR` | The account each session starts as, sent as `x-amzn-agentaccess-local-user`: `ADMINISTRATOR`, `TEMPLATE_USER`, or `TEST_USER` |
| `switchUsers` | `["TEST_USER"]` | Other accounts the agent may move to with `switch_user`. The role allows `localUser` plus these. Disable with `-c switchUsers=` |
| `modelId` | `global.anthropic.claude-sonnet-5-5` | Bedrock model or inference profile |
| `harnessName` | `workspaces_agent_access` | Letters, digits, and underscores only |
| `screenshotBucket` | _(empty)_ | Existing bucket for agent screenshots. Empty creates a new one. |
| `imageBuilderStateTools` | `true` | Give the agent the [image builder state tools](#image-builder-state-tools) (status, reboot, streaming URL). `false` deploys no gateway or function and leaves `@image_builder` out of `allowedTools`. |
| `stateToolsWaitSeconds` | `240` | How long one `status` or `reboot` call waits (1 to 840). The agent calls again to keep waiting. |
| `streamingUrlValiditySeconds` | `60` | How long you have to open a [streaming URL](#streaming-url) from the agent (1 to 60). Once open, you keep watching. `0` leaves the `streaming_url` tool out. Needs `imageBuilderStateTools`. |
| `skills` | `["amazon-workspaces-agent-access"]` | Skills from the [Agent Toolkit for AWS](https://github.com/aws/agent-toolkit-for-aws/tree/main/skills/specialized-skills/end-user-computing-skills) catalog that the agent loads on demand. Adds the `skills` loader to `allowedTools`. Disable with `-c skills=` |

`setting-up-workspaces-applications` is a provisioning skill: it runs AWS CLI commands and scripts, which this harness can't do: it has no `shell` tool, and the role's only AppStream permission is `CreateImageBuilderStreamingURL` on this image builder, which agent access uses to connect. Use it from your coding assistant or a separate harness instead.

Synth prints one warning, `AgentAccessConfig: Additional properties are not allowed` (`CloudFormation-Validate::F3002`), and it is safe to ignore. CDK checks the template against the CloudFormation resource schemas bundled in `aws-cdk-lib`, not against CloudFormation itself. In `aws-cdk-lib` 2.278 that bundled image builder schema predates `AgentAccessConfig`, and `CfnImageBuilder` doesn't model it, so the stack sets it with `add_property_override`. CloudFormation accepts the property. If you still see a second warning, for `Tools.0.Config.RemoteMcp.OutboundAuth`, your `.venv` has an older `aws-cdk-lib`: run `pip install -U -r requirements.txt`.

The stack description contains a tracking identifier (`uksb-ph2cauvnn5`) that AWS uses to count deployments of this sample. To opt out, remove it from `description` in `app.py` before you deploy.

## 2. Run a task

To try the agent in the console, open the `HarnessConsoleUrl` stack output and choose **Test Agent**:

```bash
aws cloudformation describe-stacks --stack-name WorkSpacesAgentAccessHarness \
  --query "Stacks[0].Outputs[?OutputKey=='HarnessConsoleUrl'].OutputValue" --output text
```

To run a task from the command line:

```bash
HARNESS_ARN=$(aws cloudformation describe-stacks --stack-name WorkSpacesAgentAccessHarness \
  --query "Stacks[0].Outputs[?OutputKey=='HarnessArn'].OutputValue" --output text)

python3 invoke.py --harness-arn "$HARNESS_ARN" "Open Notepad and type 'Hello World'."
```

Pass the printed `--session-id` back to continue in the same session. The first connection to an image builder can take up to 2 minutes. Only one agent can connect to an image builder at a time, and a person can't use it while agent access is enabled.

## Image builder state tools

With `imageBuilderStateTools` on (the default), the agent can check and reboot its own image builder, and create a streaming URL for you. The tools act on the builder this stack created. They take no arguments, so the agent can't name another builder.

| Tool (as the agent sees it) | What it does |
|---|---|
| `lifecycle___status` | Returns the state (`RUNNING`, `STOPPED`, `PENDING`, ...) and any state change reason or errors. While the builder is changing state, it waits for `RUNNING` or `STOPPED`. Changes nothing. |
| `lifecycle___reboot` | Image builders have no reboot API, so it stops the builder, waits for `STOPPED`, then starts it and waits for `RUNNING`. For a desktop that stops responding, or an install that needs Windows to restart. This ends the desktop session, and unsaved work is lost. It stops only a `RUNNING` builder; in any other state it only starts it. |
| `lifecycle___streaming_url` | Creates a [streaming URL](#streaming-url) for the builder, valid for `streamingUrlValiditySeconds`. Needs a `RUNNING` builder with agent access on, and refuses otherwise. Changes nothing. |

There are no start or stop tools, on purpose. While the builder is stopped, the harness can't load the `workspaces` tool, so every invocation fails before the agent replies (the runtime log shows `Failed to load tool 'workspaces' ... Connection to the MCP server was closed`). An agent that stopped its builder could never start it again. Stop and start the builder yourself, from the WorkSpaces Applications console or with the commands under [Clean up](#clean-up). To have the agent start it, turn the `workspaces` tool off for one invocation, as under [Troubleshooting](#troubleshooting), and ask it to reboot: `reboot` only starts a builder that isn't running.

Each `status` or `reboot` call waits up to `stateToolsWaitSeconds` (240 seconds by default). A tested reboot took about 2.5 minutes, so it fit in one call. A call that runs out of time returns `done: false`, and its message names the tool to call to keep waiting. If the builder never accepted the stop and is still `RUNNING`, that's `reboot` again, to restart it. If it became busy with another change instead (for example `UPDATING` or `SNAPSHOTTING`), it's `status` until it settles, then `reboot`. If the builder stopped but hasn't started yet, that's `reboot` again, which only starts it, so the builder doesn't restart twice. Once the start is under way, it's `status`, because a `reboot` that found the builder `RUNNING` would restart it again. A `FAILED` or `DELETING` builder, or a stop or start the service refuses, is reported with `done: true`, not acted on.

With the tools on, the harness system prompt gets [`prompts/image_builder_state_tools.md`](prompts/image_builder_state_tools.md). It tells the agent that you stop and start the builder and to ask before it reboots. After a reboot, it tells the agent to ask you for another message instead of retrying the desktop. The harness keeps the desktop connection it opened when your message arrived, so the first screenshot after a reboot fails, and your next message reconnects (tested in **Test Agent**). To recover from [`CONNECTION_LIMIT_REACHED`](#connection_limit_reached-before-the-agent-replies), see Troubleshooting.

To keep the agent from changing the builder's state for one call, leave `@image_builder` out of `allowedTools`. To remove the tools from the deployment, set `-c imageBuilderStateTools=false`.

```bash
python3 invoke.py --harness-arn "$HARNESS_ARN" --allowed-tool @workspaces --allowed-tool skills "<task>"
```

### Streaming URL

Ask the agent for a streaming URL (for example, "give me a streaming URL so I can watch"), and it calls `streaming_url` and gives you a link that opens the desktop in your browser. With agent access on, the link only lets you watch: you can't sign in or use the desktop. The user control mode is `VIEW_STOP`, so the viewer also gets a **Stop** button. Watching doesn't count as an agent connection, so it doesn't block the agent or cause `CONNECTION_LIMIT_REACHED` (tested). Stop ends the agent's desktop access until the image builder is stopped and started again: the agent's `reboot` tool, or the steps under [Troubleshooting](#troubleshooting). After the reboot, send one more message so the harness reconnects, as for any reboot.

You have 60 seconds to open the link. Once it is open, you keep watching until you close the viewer or the image builder stops. If it expires before you open it, ask the agent for a new one.

The URL is a credential: until it expires, anyone who has it can open the desktop, watch it, and stop the agent. It goes back to the model, so it is also kept in the session's AgentCore Memory and can appear in the harness's traces. That's why it is valid for only 60 seconds (`streamingUrlValiditySeconds`), and why [`prompts/streaming_url.md`](prompts/streaming_url.md) tells the agent to give it only to you and never to type or send it anywhere else. Without agent access, a streaming URL signs its holder in as an administrator, so the tool checks that agent access is on before it creates one, and refuses otherwise. Turning agent access off means stopping the image builder and starting it again, which takes longer than a minute, so the agent's URL has always expired by then. That's why the stack doesn't accept more than 60 seconds. IAM can't limit a URL's validity, so the 60-second limit and the agent access check are in the tool's function. The harness's own role can also create streaming URLs for this builder, because agent access uses that permission to connect, but the harness has no tool that calls AWS APIs directly.

To keep the URL out of the model entirely, leave the tool out (`-c streamingUrlValiditySeconds=0`) and create one with your own credentials:

```bash
aws appstream create-image-builder-streaming-url --name agent-access-quickstart-ib --validity 60 \
  --query StreamingURL --output text
```

## Troubleshooting

### `CONNECTION_LIMIT_REACHED` before the agent replies

The invocation fails before the agent says anything: **Test Agent** shows an error, or `invoke.py` prints `[error]`. The harness runtime log group (`/aws/bedrock-agentcore/runtimes/harness_<harnessName>-<id>-DEFAULT`, stream `runtime-logs-<session id>`) shows `Error in sync streaming` with:

```
RuntimeError: Failed to load tool 'workspaces' (type=HarnessToolType.remote_mcp, signed with SigV4 for service 'agentaccess-mcp',
region '<region>'): McpException - MCP listTools failed: CLIENT_ERROR: session has ended (CONNECTION_LIMIT_REACHED) and cannot
be resumed; stop polling and start a new session. Another agentic client is already connected
```

A previous agent didn't end its connection to the image builder, and only one agent can be connected at a time. The harness loads every enabled tool before it starts the agent, and this failure ends the invocation, so the agent never sees the error. Every invocation that loads the `workspaces` tool fails the same way, including one in a new session.

Reboot the image builder to reset its connections, then run the task again. Either:

- **With the image builder state tools.** Turn the `workspaces` tool off for one invocation so the harness doesn't try to connect to the desktop. In **Test Agent**, toggle the `workspaces` tool off. With `invoke.py`, pass `--allowed-tool @image_builder`; that should have the same effect, but this sample has only tested the console toggle. Ask the agent to reboot the image builder. It reports when the builder is `RUNNING` and reminds you to turn the desktop tools back on; it can't take a screenshot until you do. Turn `workspaces` back on and run the task. In testing, the first screenshot after turning it back on connected at once.
- **From the command line:**

```bash
IB=agent-access-quickstart-ib
state() { aws appstream describe-image-builders --names "$IB" --query 'ImageBuilders[0].State' --output text; }
aws appstream stop-image-builder --name "$IB"
until [ "$(state)" = STOPPED ]; do sleep 15; done
aws appstream start-image-builder --name "$IB"
until [ "$(state)" = RUNNING ]; do sleep 15; done
```

The first connection after a start can take up to 2 minutes.

To keep this from happening, the harness system prompt includes [`prompts/desktop_session.md`](prompts/desktop_session.md), which tells the agent to call `close_session` when it finishes a task. That releases the desktop so the next agent can connect, and leaves the builder running. The next task in the same session reconnects on its own (about 5 seconds in testing). A connection can still be left open if an invocation ends early, for example on an error, a timeout, or when you stop it. If that happens, ask the agent to close the session, or reboot as above.

## Clean up

`cdk destroy -c region="$AWS_REGION"` deletes the harness, the image builder, the state tools gateway and function (with its logs), the roles, and the VPC it created. If it fails on the image builder, stop the builder and run `cdk destroy` again. The screenshot bucket it created is kept; its name is in the `ScreenshotBucketName` output. Deleting it permanently removes every screenshot, so do it yourself when you no longer need them (`aws s3 rm s3://<bucket> --recursive`, then `aws s3api delete-bucket --bucket <bucket>`). To stop instance billing without deleting anything, stop the builder instead (the agent can't), and start it again when you need it:

```bash
aws appstream stop-image-builder --name agent-access-quickstart-ib
aws appstream start-image-builder --name agent-access-quickstart-ib
```
