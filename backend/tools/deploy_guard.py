"""Deployment safety guard preserving live SchedulerState=ENABLED and safe Gate 5B defaults."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STAGED_TEMPLATE = REPO_ROOT / ".aws-sam" / "build" / "template.yaml"
DEFAULT_STACK_NAME = "pala-dev"
DEFAULT_REGION = "ap-southeast-2"
DEFAULT_PROFILE = "pala"

DescribeStackParamsFn = Callable[[str, str, str], dict[str, str]]


@dataclass(frozen=True)
class DeployGuardPlan:
    """Validated CloudFormation/SAM deploy parameters and command preview."""

    stack_name: str
    region: str
    profile: str
    template_path: str
    existing_scheduler_state: str | None
    resolved_scheduler_state: str
    resolved_delivery_enabled: str
    parameter_overrides: list[str]
    sam_deploy_args: list[str]


def fetch_stack_parameters_cli(stack_name: str, region: str, profile: str) -> dict[str, str]:
    """Read current CloudFormation stack parameters via AWS CLI; returns {} if stack is absent."""
    aws_exe = shutil.which("aws")
    if aws_exe is None:
        raise FileNotFoundError("AWS CLI ('aws') not found in PATH.")
    cmd = [
        aws_exe,
        "cloudformation",
        "describe-stacks",
        "--stack-name",
        stack_name,
        "--region",
        region,
        "--profile",
        profile,
        "--query",
        "Stacks[0].Parameters",
        "--output",
        "json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "does not exist" in stderr:
            return {}
        raise RuntimeError(f"Failed to query stack '{stack_name}': {stderr}")
    raw = json.loads(proc.stdout or "[]")
    if not isinstance(raw, list):
        return {}
    return {
        str(item["ParameterKey"]): str(item["ParameterValue"])
        for item in raw
        if isinstance(item, dict) and "ParameterKey" in item and "ParameterValue" in item
    }


def validate_deploy_plan(
    *,
    stack_name: str = DEFAULT_STACK_NAME,
    region: str = DEFAULT_REGION,
    profile: str = DEFAULT_PROFILE,
    template_path: Path = DEFAULT_STAGED_TEMPLATE,
    requested_scheduler_state: str | None = None,
    requested_delivery_enabled: str = "false",
    telegram_ssm_prefix: str | None = None,
    developer_test_chat_ids: str | None = None,
    allow_disable_scheduler: bool = False,
    allow_enable_delivery: bool = False,
    require_built_template: bool = True,
    describe_stack_params: DescribeStackParamsFn = fetch_stack_parameters_cli,
) -> DeployGuardPlan:
    """Validate SAM deployment parameters before updating an existing stack or creating a new one."""
    resolved_tpl = template_path.resolve()
    root_tpl = (REPO_ROOT / "template.yaml").resolve()
    if resolved_tpl == root_tpl:
        raise ValueError(
            "Refusing deploy from raw root template.yaml; build and deploy from .aws-sam/build/template.yaml."
        )
    if require_built_template and not resolved_tpl.exists():
        raise FileNotFoundError(
            f"Staged SAM build template not found at {resolved_tpl}. Run `py -3.12 -m backend.tools.build_sam` first."
        )

    existing_params = describe_stack_params(stack_name, region, profile)
    existing_scheduler = existing_params.get("SchedulerState")

    if existing_scheduler == "ENABLED":
        if requested_scheduler_state == "DISABLED" and not allow_disable_scheduler:
            raise ValueError(
                f"Guard blocked deploy: existing stack '{stack_name}' has SchedulerState=ENABLED. "
                "Preserve SchedulerState=ENABLED or pass explicit override only when disabling intentionally."
            )
        resolved_scheduler = requested_scheduler_state or "ENABLED"
    else:
        resolved_scheduler = requested_scheduler_state or "DISABLED"

    if resolved_scheduler not in ("DISABLED", "ENABLED"):
        raise ValueError(f"Unsupported SchedulerState: {resolved_scheduler!r}")

    norm_delivery = requested_delivery_enabled.strip().lower()
    if norm_delivery not in ("false", "true"):
        raise ValueError(f"Unsupported TelegramDeliveryEnabled value: {requested_delivery_enabled!r}")
    if norm_delivery != "false" and not allow_enable_delivery:
        raise ValueError(
            "Guard blocked deploy: TelegramDeliveryEnabled must remain 'false' during initial Gate 5B deployment."
        )

    overrides = [
        f"SchedulerState={resolved_scheduler}",
        f"TelegramDeliveryEnabled={norm_delivery}",
    ]
    ssm_prefix = telegram_ssm_prefix or existing_params.get("TelegramSsmPrefix")
    if ssm_prefix:
        overrides.append(f"TelegramSsmPrefix={ssm_prefix}")
    if developer_test_chat_ids is not None:
        overrides.append(f"DeveloperTestChatIds={developer_test_chat_ids}")

    sam_args = [
        "sam",
        "deploy",
        "--template-file",
        str(resolved_tpl),
        "--stack-name",
        stack_name,
        "--region",
        region,
        "--profile",
        profile,
        "--capabilities",
        "CAPABILITY_IAM",
        "--no-execute-changeset",
        "--parameter-overrides",
        *overrides,
    ]
    return DeployGuardPlan(
        stack_name=stack_name,
        region=region,
        profile=profile,
        template_path=str(resolved_tpl),
        existing_scheduler_state=existing_scheduler,
        resolved_scheduler_state=resolved_scheduler,
        resolved_delivery_enabled=norm_delivery,
        parameter_overrides=overrides,
        sam_deploy_args=sam_args,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Gate 5B SAM deployment parameters safely.")
    parser.add_argument("--stack-name", default=DEFAULT_STACK_NAME)
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument("--template-file", type=Path, default=DEFAULT_STAGED_TEMPLATE)
    parser.add_argument("--scheduler-state", choices=("DISABLED", "ENABLED"), default=None)
    parser.add_argument("--telegram-delivery-enabled", choices=("false", "true"), default="false")
    parser.add_argument("--telegram-ssm-prefix", default=None)
    parser.add_argument("--allow-disable-scheduler", action="store_true")
    parser.add_argument("--allow-enable-delivery", action="store_true")
    args = parser.parse_args(argv)

    plan = validate_deploy_plan(
        stack_name=args.stack_name,
        region=args.region,
        profile=args.profile,
        template_path=args.template_file,
        requested_scheduler_state=args.scheduler_state,
        requested_delivery_enabled=args.telegram_delivery_enabled,
        telegram_ssm_prefix=args.telegram_ssm_prefix,
        allow_disable_scheduler=args.allow_disable_scheduler,
        allow_enable_delivery=args.allow_enable_delivery,
    )
    print(json.dumps(plan.__dict__, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
