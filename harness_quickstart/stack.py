# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""AgentCore Harness and a WorkSpaces Applications image builder it drives through agent access."""

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import jsii
from aws_cdk import AssetHashType, BundlingOptions, CfnOutput, Duration, ILocalBundling, RemovalPolicy, Stack
from aws_cdk import aws_appstream as appstream
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from constructs import Construct, IDependable

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SYSTEM_PROMPT_PATH = REPO_ROOT / "agents" / "generic_cua" / "prompts" / "system_prompt.md"
# Harness-only addendum, added when the image builder state tools are on. generic_cua shares the
# prompt above but has no state tools, so this guidance can't go in that file.
STATE_TOOLS_PROMPT_PATH = HERE / "prompts" / "image_builder_state_tools.md"
# Harness-only, always added: close the desktop session when a task is finished, so a stale connection
# doesn't block the next agent (CONNECTION_LIMIT_REACHED). generic_cua closes its session in code instead.
SESSION_PROMPT_PATH = HERE / "prompts" / "desktop_session.md"
# Harness-only, added when the streaming_url tool is on: the URL is a credential, so give it only to the user.
STREAMING_URL_PROMPT_PATH = HERE / "prompts" / "streaming_url.md"
IMAGE_BUILDER_TOOLS_DIR = HERE / "image_builder_tools"
# The SDK bundled with the tools function. The Lambda runtime's built-in one can be too old to report agent access.
IMAGE_BUILDER_TOOLS_REQUIREMENTS = IMAGE_BUILDER_TOOLS_DIR / "requirements.txt"

MCP_SERVICE = "agentaccess-mcp"
MCP_TOOL_NAME = "workspaces"
LOCAL_USERS = ("ADMINISTRATOR", "TEMPLATE_USER", "TEST_USER")
# WorkSpaces skills in the AWS Skills catalog bundled with the harness runtime (Agent Toolkit for AWS).
SKILLS_CATALOG_PREFIX = "specialized-skills/end-user-computing-skills"
SKILL_LOADER_TOOL = "skills"
# Agent actions enabled on the image builder (COMPUTER_INPUT requires COMPUTER_VISION).
AGENT_ACTIONS = ("COMPUTER_VISION", "COMPUTER_INPUT", "FORWARD_MCP_TOOLS")
# Image builder state tools: a harness tool backed by an AgentCore Gateway with one Lambda target.
# The agent sees them as lifecycle___status, ___reboot and ___streaming_url (the harness prefixes remote MCP
# tools with the tool name, but not gateway tools).
IMAGE_BUILDER_TOOL_NAME = "image_builder"
LIFECYCLE_TARGET_NAME = "lifecycle"
# Lambda runs at most 15 minutes; keep a minute for describe calls and a cold start.
MAX_STATE_TOOLS_WAIT_SECONDS = 840
# The streaming URL goes back to the model and stays in the session's memory, so keep it short-lived.
# Validity only limits when the URL can be opened: a viewer who opened it keeps watching. Without agent
# access, the URL signs its holder in as an administrator. Turning agent access off means stopping the
# image builder and starting it again, which takes longer than a minute, so a URL of at most 60 seconds
# has always expired by then. The API allows up to 604800 seconds and IAM can't limit it, so this check (and the
# tools function, which passes the value) is the limit.
MAX_STREAMING_URL_VALIDITY_SECONDS = 60
# Gateway names allow letters, digits and single hyphens between characters, up to 48 characters.
GATEWAY_NAME_SUFFIX = "-image-builder"
MAX_GATEWAY_NAME_LENGTH = 48


@jsii.implements(ILocalBundling)
class PipBundling:
    """Bundle the tools function on this machine: pip installs its SDK next to handler.py, without Docker.

    The SDK is pure Python, so wheels for the Lambda runtime install on any machine. --no-compile keeps the
    output the same from one synth to the next. It always bundles or fails: if pip fails, synth stops with pip's
    error (Docker bundling would need PyPI too, so it isn't offered as a fallback).
    """

    def try_bundle(self, output_dir: str, *_args, **_options) -> bool:
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile",
                "--requirement", str(IMAGE_BUILDER_TOOLS_REQUIREMENTS), "--target", output_dir,
                "--platform", "manylinux2014_aarch64", "--implementation", "cp", "--python-version", "3.13",
                "--only-binary=:all:",
            ],
            check=True,
        )
        shutil.copy2(IMAGE_BUILDER_TOOLS_DIR / "handler.py", output_dir)
        return True


class StateTools(NamedTuple):
    gateway: agentcore.Gateway
    target: agentcore.GatewayTarget


def gateway_name(harness_name: str) -> str:
    """The state tools gateway's name, derived from the harness name.

    Harness names allow underscores anywhere (my__harness, my_harness_), and gateway names don't allow
    leading, trailing or repeated hyphens, so collapse and trim them, and shorten the name to fit.
    """
    base = re.sub("-+", "-", harness_name.replace("_", "-")).strip("-")
    return base[:MAX_GATEWAY_NAME_LENGTH - len(GATEWAY_NAME_SUFFIX)].rstrip("-") + GATEWAY_NAME_SUFFIX


def load_prompt(path: Path) -> str:
    """Read a prompt file without its YAML frontmatter (same rule as lib/agent_common.py)."""
    content = path.read_text()
    if content.startswith("---"):
        end = content.find("---", 3)
        if end != -1:
            content = content[end + 3:].strip()
    return content


class AgentAccessHarnessStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        harness_name: str,
        image_builder_name: str,
        local_user: str,
        model_id: str,
        screenshot_bucket: str | None = None,
        skills: list[str] | None = None,
        switch_users: list[str] | None = None,
        image_name: str,
        instance_type: str,
        subnet_id: str | None = None,
        security_group_id: str | None = None,
        availability_zone: str | None = None,
        default_internet_access: bool = True,
        image_builder_state_tools: bool = True,
        state_tools_wait_seconds: int = 240,
        streaming_url_validity_seconds: int = 60,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if image_builder_state_tools and not 0 < state_tools_wait_seconds <= MAX_STATE_TOOLS_WAIT_SECONDS:
            raise ValueError(
                f"stateToolsWaitSeconds must be 1 to {MAX_STATE_TOOLS_WAIT_SECONDS}, got {state_tools_wait_seconds}"
            )
        if not 0 <= streaming_url_validity_seconds <= MAX_STREAMING_URL_VALIDITY_SECONDS:
            raise ValueError(
                f"streamingUrlValiditySeconds must be 0 (off) to {MAX_STREAMING_URL_VALIDITY_SECONDS}, "
                f"got {streaming_url_validity_seconds}"
            )
        # streaming_url is served by the state tools function and gateway, so it is off without them.
        if not image_builder_state_tools:
            streaming_url_validity_seconds = 0

        # local_user is the account the session starts as (the header). switch_users are the
        # other accounts the agent may move to with switch_user.
        allowed_users = list(dict.fromkeys([local_user, *(switch_users or [])]))
        invalid = [u for u in allowed_users if u not in LOCAL_USERS]
        if invalid:
            raise ValueError(f"local users must be in {LOCAL_USERS}, got {invalid}")

        region, account, partition = self.region, self.account, self.partition
        image_builder_arn = f"arn:{partition}:appstream:{region}:{account}:image-builder/{image_builder_name}"

        # ── Screenshot bucket ────────────────────────────────────────────────
        # Every screenshot the agent takes is uploaded here, under agentaccess/screenshots/.
        bucket_name, bucket_policy = self._screenshot_bucket(screenshot_bucket)
        screenshot_bucket_arn = f"arn:{partition}:s3:::{bucket_name}"

        # ── Image builder ────────────────────────────────────────────────────
        subnet_ids, security_group_ids, internet_ready = self._network(subnet_id, security_group_id, availability_zone)
        image_builder = appstream.CfnImageBuilder(
            self,
            "ImageBuilder",
            name=image_builder_name,
            description="Image builder driven by the WorkSpaces agent access harness",
            instance_type=instance_type,
            image_name=image_name,
            # Agent access needs a recent WorkSpaces Applications agent on the image.
            appstream_agent_version="LATEST",
            disable_imdsv1=True,
            enable_default_internet_access=default_internet_access,
            vpc_config=appstream.CfnImageBuilder.VpcConfigProperty(
                subnet_ids=subnet_ids,
                security_group_ids=security_group_ids,
            ),
        )
        agent_access_config = {
            "Settings": [{"AgentAction": action, "Permission": "ENABLED"} for action in AGENT_ACTIONS],
            "ScreenResolution": "W_1280xH_720",
            "ScreenImageFormat": "PNG",
            "UserControlMode": "VIEW_STOP",
            "ScreenshotsUploadEnabled": True,
            "S3BucketArn": screenshot_bucket_arn,
        }
        if internet_ready is not None:
            # The service rejects a subnet without its internet gateway route as "not a public subnet",
            # so wait for the route and route table association, not just the subnet.
            image_builder.node.add_dependency(internet_ready)
        if bucket_policy is not None:
            # The service checks the bucket (with the policy's ListBucket grant) when it creates the builder.
            image_builder.node.add_dependency(bucket_policy)
        # CloudFormation supports AgentAccessConfig, but CfnImageBuilder (aws-cdk-lib 2.278) doesn't model it
        # yet, and the schema synth validates against predates it: synth prints one F3002 warning for it.
        image_builder.add_property_override("AgentAccessConfig", agent_access_config)
        # The StreamingUrl attribute is deliberately not exported: it signs anyone in as an administrator.

        # ── Execution role ───────────────────────────────────────────────────
        role = iam.Role(
            self,
            "HarnessExecutionRole",
            assumed_by=iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
            description="Execution role for the WorkSpaces agent access harness",
        )

        # Model invocation (global inference profile routes to foundation models in any Region).
        role.add_to_policy(iam.PolicyStatement(
            sid="BedrockModelInvocation",
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=[
                f"arn:{partition}:bedrock:*::foundation-model/*",
                f"arn:{partition}:bedrock:{region}:{account}:inference-profile/{model_id}",
            ],
        ))

        # Managed harness container pull, tracing, logs, metrics, workload identity.
        role.add_to_policy(iam.PolicyStatement(
            sid="EcrPublicPull",
            actions=["ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"],
            resources=["*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="XRay",
            actions=[
                "xray:PutTraceSegments", "xray:PutTelemetryRecords",
                "xray:GetSamplingRules", "xray:GetSamplingTargets",
            ],
            resources=["*"],
        ))
        runtime_logs = f"arn:{partition}:logs:{region}:{account}:log-group:/aws/bedrock-agentcore/runtimes/*"
        role.add_to_policy(iam.PolicyStatement(
            sid="LogsGroup",
            actions=["logs:CreateLogGroup", "logs:DescribeLogStreams"],
            resources=[runtime_logs],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="LogsDescribeGroups",
            actions=["logs:DescribeLogGroups"],
            resources=[f"arn:{partition}:logs:{region}:{account}:log-group:*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="LogsStream",
            actions=["logs:CreateLogStream", "logs:PutLogEvents"],
            resources=[f"{runtime_logs}:log-stream:*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="Metrics",
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}},
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="WorkloadIdentity",
            actions=["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT"],
            resources=[
                f"arn:{partition}:bedrock-agentcore:{region}:{account}:workload-identity-directory/default",
                f"arn:{partition}:bedrock-agentcore:{region}:{account}:workload-identity-directory/default/workload-identity/harness_{harness_name}-*",
            ],
        ))

        # Agent access MCP: only this image builder, only as the allowed built-in users.
        # LocalUser is set only on requests that sign an account in (connect, reconnect, and
        # switch_user, where it is the destination), hence StringEqualsIfExists.
        role.add_to_policy(iam.PolicyStatement(
            sid="AgentAccessMcpImageBuilder",
            actions=[f"{MCP_SERVICE}:*"],
            resources=["*"],
            conditions={
                "ArnEquals": {f"{MCP_SERVICE}:ImageBuilderArn": image_builder_arn},
                "StringEqualsIfExists": {f"{MCP_SERVICE}:LocalUser": allowed_users},
            },
        ))
        # Agent access needs this on the agent's own credentials: given the image builder name, the MCP server
        # creates the streaming session with the caller's permissions. Only this builder. The harness has no tool
        # that calls AWS APIs, so the model can't use it directly; the streaming_url tool's 60 s limit and agent
        # access check are in the tools function, not in IAM.
        role.add_to_policy(iam.PolicyStatement(
            sid="AppStreamImageBuilderStreamingUrl",
            actions=["appstream:CreateImageBuilderStreamingURL"],
            resources=[image_builder_arn],
        ))
        # The service uploads screenshots with the connecting agent's credentials.
        role.add_to_policy(iam.PolicyStatement(
            sid="AgentScreenshots",
            actions=["s3:PutObject"],
            resources=[f"{screenshot_bucket_arn}/agentaccess/screenshots/*"],
        ))

        # ── Harness tools ────────────────────────────────────────────────────
        tools = [
            agentcore.CfnHarness.HarnessToolProperty(
                type="remote_mcp",
                name=MCP_TOOL_NAME,
                config=agentcore.CfnHarness.HarnessToolConfigurationProperty(
                    remote_mcp=agentcore.CfnHarness.HarnessRemoteMcpConfigProperty(
                        url=f"https://{MCP_SERVICE}.{region}.api.aws/mcp",
                        headers={
                            "x-amzn-agentaccess-workspaces-applications-image-builder-name": image_builder_name,
                            "x-amzn-agentaccess-local-user": local_user,
                        },
                        # Sign MCP requests with SigV4 as the execution role.
                        outbound_auth=agentcore.CfnHarness.HarnessRemoteMcpOutboundAuthProperty(
                            aws_iam=agentcore.CfnHarness.IamCredentialProviderProperty(
                                service=MCP_SERVICE, region=region,
                            ),
                        ),
                    ),
                ),
            ),
        ]
        # Only the desktop tools (and the image builder state tools and skill loader when enabled).
        # No shell or filesystem built-ins.
        allowed_tools = [f"@{MCP_TOOL_NAME}"]

        # Image builder state tools: status and reboot (and streaming_url) for this image builder.
        # For these tools the harness role gets only InvokeGateway on this gateway. Starting and stopping the builder,
        # and creating streaming URLs for the user, belong to the Lambda function behind it.
        state_tools = None
        if image_builder_state_tools:
            state_tools = self._state_tools(
                harness_name, image_builder_name, image_builder_arn, state_tools_wait_seconds,
                streaming_url_validity_seconds,
            )
            role.add_to_policy(iam.PolicyStatement(
                sid="ImageBuilderStateToolsGateway",
                actions=["bedrock-agentcore:InvokeGateway"],
                resources=[state_tools.gateway.gateway_arn],
            ))
            tools.append(agentcore.CfnHarness.HarnessToolProperty(
                type="agentcore_gateway",
                name=IMAGE_BUILDER_TOOL_NAME,
                config=agentcore.CfnHarness.HarnessToolConfigurationProperty(
                    agent_core_gateway=agentcore.CfnHarness.HarnessAgentCoreGatewayConfigProperty(
                        gateway_arn=state_tools.gateway.gateway_arn,
                        # SigV4 as the execution role, matching the gateway's AWS_IAM authorizer.
                        outbound_auth=agentcore.CfnHarness.HarnessGatewayOutboundAuthProperty(aws_iam={}),
                    ),
                ),
            ))
            allowed_tools.append(f"@{IMAGE_BUILDER_TOOL_NAME}")
        if skills:
            allowed_tools.append(SKILL_LOADER_TOOL)

        # ── Harness ──────────────────────────────────────────────────────────
        prompt_paths = [SYSTEM_PROMPT_PATH, SESSION_PROMPT_PATH]
        if state_tools:
            prompt_paths.append(STATE_TOOLS_PROMPT_PATH)
        if streaming_url_validity_seconds:
            prompt_paths.append(STREAMING_URL_PROMPT_PATH)
        harness = agentcore.CfnHarness(
            self,
            "Harness",
            harness_name=harness_name,
            execution_role_arn=role.role_arn,
            model=agentcore.CfnHarness.HarnessModelConfigurationProperty(
                bedrock_model_config=agentcore.CfnHarness.HarnessBedrockModelConfigProperty(model_id=model_id),
            ),
            system_prompt=[
                agentcore.CfnHarness.HarnessSystemContentBlockProperty(text=load_prompt(path))
                for path in prompt_paths
            ],
            tools=tools,
            skills=[
                agentcore.CfnHarness.HarnessSkillProperty(
                    aws_skills=agentcore.CfnHarness.HarnessSkillAwsSkillsSourceProperty(
                        paths=[f"{SKILLS_CATALOG_PREFIX}/{name}" for name in skills],
                    ),
                ),
            ] if skills else None,
            allowed_tools=allowed_tools,
        )
        harness.node.add_dependency(role)
        # The harness connects to the builder by name, so create the builder first.
        harness.node.add_dependency(image_builder)
        if state_tools:
            # The gateway lists no tools until its target exists.
            harness.node.add_dependency(state_tools.target)

        # The harness creates a managed AgentCore Memory for session context. Grant access to
        # that memory only. A separate policy (not the role's default policy) avoids a
        # dependency cycle: it references the harness, and the harness depends on the role.
        iam.Policy(
            self,
            "HarnessMemoryPolicy",
            roles=[role],
            statements=[iam.PolicyStatement(
                sid="AgentCoreManagedMemory",
                actions=[
                    "bedrock-agentcore:CreateEvent",
                    "bedrock-agentcore:DeleteEvent",
                    "bedrock-agentcore:GetEvent",
                    "bedrock-agentcore:ListEvents",
                    "bedrock-agentcore:RetrieveMemoryRecords",
                ],
                resources=[harness.attr_memory_managed_memory_configuration_arn],
            )],
        )

        CfnOutput(self, "HarnessArn", value=harness.attr_arn)
        CfnOutput(self, "HarnessId", value=harness.attr_harness_id)
        CfnOutput(
            self,
            "HarnessConsoleUrl",
            description="Open the harness in the AgentCore console, then choose Test Agent",
            value=f"https://{region}.console.aws.amazon.com/bedrock-agentcore/harnesses/{harness.attr_harness_id}",
        )
        CfnOutput(self, "ExecutionRoleArn", value=role.role_arn)
        CfnOutput(self, "ImageBuilderArn", value=image_builder_arn)
        CfnOutput(self, "ImageBuilderName", value=image_builder.name)
        if state_tools:
            CfnOutput(self, "ImageBuilderStateToolsGatewayArn", value=state_tools.gateway.gateway_arn)
        CfnOutput(self, "ScreenshotBucketName", value=bucket_name)

    def _state_tools(
        self, harness_name: str, image_builder_name: str, image_builder_arn: str, wait_seconds: int,
        streaming_url_validity_seconds: int,
    ) -> StateTools:
        """Gateway with one Lambda target that serves status and reboot for the image builder, plus
        streaming_url when streaming_url_validity_seconds is not 0.

        There are no start or stop tools: while the builder is stopped, every harness invocation fails when it
        loads the desktop tool, so an agent that stopped its builder could never start it. The user stops and
        starts it.

        The gateway uses the AWS_IAM authorizer, so only principals granted bedrock-agentcore:InvokeGateway
        on it (the harness role) can call the tools. The builder's name is fixed in the function's
        environment, so the agent can't name another one, and the function's role can start and stop it
        (for reboot) and create streaming URLs for only that builder. The URL's validity is fixed there too.
        """
        tool_names = "status, reboot and streaming_url" if streaming_url_validity_seconds else "status and reboot"
        environment = {"IMAGE_BUILDER_NAME": image_builder_name, "WAIT_SECONDS": str(wait_seconds)}
        if streaming_url_validity_seconds:
            environment["STREAMING_URL_VALIDITY_SECONDS"] = str(streaming_url_validity_seconds)
        function = lambda_.Function(
            self,
            "ImageBuilderToolsFunction",
            description=f"{tool_names} for the agent access image builder",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            # handler.py with a pinned SDK. The runtime's built-in one can be older than botocore 1.44.3, which
            # drops AgentAccessConfig from DescribeImageBuilders, so streaming_url would always refuse.
            code=lambda_.Code.from_asset(
                str(IMAGE_BUILDER_TOOLS_DIR),
                # Hash the source (handler.py and requirements.txt), so the function changes only when they do.
                # Leave out files that tests, Python and Finder write there.
                asset_hash_type=AssetHashType.SOURCE,
                exclude=["__pycache__", "*.pyc", ".DS_Store"],
                bundling=BundlingOptions(
                    # CDK requires an image, but PipBundling always bundles locally, so it isn't used.
                    image=lambda_.Runtime.PYTHON_3_13.bundling_image,
                    local=PipBundling(),
                ),
            ),
            timeout=Duration.seconds(wait_seconds + 60),
            environment=environment,
            log_group=logs.LogGroup(
                self,
                "ImageBuilderToolsLogs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=RemovalPolicy.DESTROY,
            ),
        )
        # reboot is stop, then start.
        function.add_to_role_policy(iam.PolicyStatement(
            sid="StartStopImageBuilder",
            actions=["appstream:StartImageBuilder", "appstream:StopImageBuilder"],
            resources=[image_builder_arn],
        ))
        if streaming_url_validity_seconds:
            function.add_to_role_policy(iam.PolicyStatement(
                sid="ImageBuilderStreamingUrl",
                actions=["appstream:CreateImageBuilderStreamingURL"],
                resources=[image_builder_arn],
            ))
        # DescribeImageBuilders has no resource-level permissions. The function names the builder.
        function.add_to_role_policy(iam.PolicyStatement(
            sid="DescribeImageBuilders",
            actions=["appstream:DescribeImageBuilders"],
            resources=["*"],
        ))

        gateway = agentcore.Gateway(
            self,
            "ImageBuilderToolsGateway",
            gateway_name=gateway_name(harness_name),
            description="Image builder state tools for the agent access harness",
            # SigV4 callers only; without this the construct creates a Cognito authorizer.
            authorizer_configuration=agentcore.GatewayAuthorizer.using_aws_iam(),
            # No semantic search: it would add a search tool, and a handful of tools need no search.
            protocol_configuration=agentcore.McpProtocolConfiguration(
                supported_versions=[
                    agentcore.MCPProtocolVersion.MCP_2025_03_26,
                    agentcore.MCPProtocolVersion.MCP_2025_06_18,
                    agentcore.MCPProtocolVersion.MCP_2025_11_25,
                    agentcore.MCPProtocolVersion.MCP_2026_07_28,
                ],
            ),
        )
        no_input = agentcore.SchemaDefinition(type=agentcore.SchemaDefinitionType.OBJECT, properties={})
        wait_note = (
            f"Waits up to {wait_seconds} seconds. If the result has done=false, the builder is still "
            "changing state: call the tool the message names to keep waiting."
        )
        tools = [
            agentcore.ToolDefinition(
                name="status",
                description=(
                    "Report the image builder's state (RUNNING, STOPPED, PENDING, STOPPING, ...) without "
                    "changing it. Use it when the desktop tools can't connect. If the builder is changing "
                    f"state, waits for it to become RUNNING or STOPPED. {wait_note}"
                ),
                input_schema=no_input,
            ),
            agentcore.ToolDefinition(
                name="reboot",
                description=(
                    "Restart the image builder: stop it, wait until it is STOPPED, then start it and wait until "
                    "it is RUNNING. Use it when the desktop stops responding, an installed application needs "
                    "Windows to restart, or the user asks. This ends the desktop session and closes every "
                    "application, so unsaved work is lost: save first. If the builder isn't RUNNING, reboot only "
                    "starts it: that finishes an unfinished reboot, or starts the builder when the user asks. "
                    "There are no stop or start tools: the user stops and starts the builder. After it is "
                    f"RUNNING, take a screenshot to reconnect. {wait_note}"
                ),
                input_schema=no_input,
            ),
        ]
        if streaming_url_validity_seconds:
            tools.append(agentcore.ToolDefinition(
                name="streaming_url",
                description=(
                    "Create a streaming URL that opens this desktop in the user's browser, so they can watch you "
                    "work. Use it only when the user asks for a streaming URL or a way to watch. The viewer can "
                    "only watch, and can choose Stop, which ends your desktop access until the image builder "
                    "restarts. The URL is a credential: give it to the user exactly as returned, and never type, "
                    "paste or send it anywhere else. The user has "
                    f"{streaming_url_validity_seconds} seconds to open it, and keeps watching after that; call again "
                    "for a new one. The builder must be RUNNING."
                ),
                input_schema=no_input,
            ))
        target = gateway.add_lambda_target(
            "LifecycleTarget",
            gateway_target_name=LIFECYCLE_TARGET_NAME,
            description=f"Image builder {tool_names}",
            lambda_function=function,
            tool_schema=agentcore.ToolSchema.from_inline(tools),
        )
        return StateTools(gateway, target)

    def _screenshot_bucket(self, existing: str | None) -> tuple[str, s3.BucketPolicy | None]:
        """Name of the screenshot bucket, and the bucket policy the image builder must wait for.

        Uses an existing bucket when one is named (its policy must already let WorkSpaces Applications
        list it). Otherwise creates a private bucket: Block Public Access on, SSE-S3, TLS required,
        and ListBucket for the WorkSpaces Applications service principal from this account only.
        The bucket is retained when the stack is deleted, because it holds the record of the agent's work,
        but removed if the stack's first deploy rolls back, so a failed deploy leaves no empty bucket behind.
        """
        if existing:
            return existing, None
        bucket = s3.Bucket(
            self,
            "ScreenshotBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
        )
        bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="AllowWorkSpacesApplicationsBucketCheck",
            principals=[iam.ServicePrincipal("appstream.amazonaws.com")],
            actions=["s3:ListBucket"],
            resources=[bucket.bucket_arn],
            conditions={"StringEquals": {"aws:SourceAccount": self.account}},
        ))
        # Keep the policy (TLS-only, service grant) on the bucket that is retained.
        bucket.policy.apply_removal_policy(RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE)
        return bucket.bucket_name, bucket.policy

    def _network(
        self, subnet_id: str | None, security_group_id: str | None, availability_zone: str | None,
    ) -> tuple[list[str], list[str], IDependable | None]:
        """Subnet and security group for the image builder.

        Also returns what the builder must wait for before the subnet counts as public (None for a
        given subnet). Uses the given ones, or creates a VPC with one public subnet and a security group with no
        inbound rules. Nothing connects to the builder directly: people and agents reach it through
        WorkSpaces Applications streaming and the agent access MCP server. Outbound is open so the
        builder can download software and reach AWS APIs (for example, the screenshot bucket).
        """
        if subnet_id or security_group_id:
            if not (subnet_id and security_group_id):
                raise ValueError("set both subnetId and securityGroupId, or neither")
            return [subnet_id], [security_group_id], None

        az_args = {"availability_zones": [availability_zone]} if availability_zone else {"max_azs": 1}
        vpc = ec2.Vpc(
            self,
            "Vpc",
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
            ],
            restrict_default_security_group=True,
            **az_args,
        )
        security_group = ec2.SecurityGroup(
            self,
            "ImageBuilderSecurityGroup",
            vpc=vpc,
            description="Agent access image builder: no inbound rules",
            allow_all_outbound=True,
        )
        subnet = vpc.public_subnets[0]
        return [subnet.subnet_id], [security_group.security_group_id], subnet.internet_connectivity_established
