#!/usr/bin/env python3
"""Puts Nova on AWS, and takes it away again. Explained in CLOUD.md.

    python infra/deploy.py              build the image, upload it, create or update everything, ask a question
    python infra/deploy.py show         the address and how to use it
    python infra/deploy.py destroy      delete everything that this script has created, also the data

Needs Docker, Terraform and the AWS CLI, but no Python packages. Sign in first:

    aws login --profile nova --region us-east-2
"""

import argparse
import base64
import hashlib
import json
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from nova.client import SETTINGS_FILE, ApiError, Nova, setting  # noqa: E402

TERRAFORM_SETTINGS = ROOT / "infra" / "nova.auto.tfvars.json"      # Terraform reads this file by itself
PROFILE, REGION = "nova", "us-east-2"
MODEL = "openai.gpt-oss-20b"
MESSAGES_PER_DAY = 300


def run(*command, **options):
    try:
        return subprocess.run(command, cwd=ROOT, check=True, text=True, encoding="utf-8", **options).stdout
    except subprocess.CalledProcessError as e:
        sys.exit(f"\n{command[0]} stopped with an error (see above): {' '.join(command[:4])} ...\n{e.stderr or ''}")


def aws(*command):
    return run("aws", *command, "--profile", PROFILE, "--region", REGION, capture_output=True).strip()


def terraform(*command, **options):
    return run("terraform", "-chdir=infra", *command, **options)


def output(name):
    return terraform("output", "-raw", name, capture_output=True).strip()


def check_sign_in():
    for program in ("aws", "docker", "terraform"):
        if not shutil.which(program):
            sys.exit(f"The program {program} is missing (see CLOUD.md).")
    me = json.loads(aws("sts", "get-caller-identity"))
    if me["Arn"].endswith(":root"):
        sys.exit("You are signed in as the root user, who can do everything in the account, also close it. "
                 "Make an IAM user and sign in as that one (see CLOUD.md).")
    print(f"Signed in to AWS account {me['Account']} as {me['Arn'].rsplit('/', 1)[-1]}")


def secret(name):
    """A random secret from .env, made when it is needed for the first time. It stays on this computer: AWS
    gets only its SHA-256 digest, which is enough to recognize it."""
    value = setting(name)
    if not value:
        value = secrets.token_urlsafe(18)
        with SETTINGS_FILE.open("a", encoding="utf-8") as file:
            file.write(f"\n{name}={value}\n")
        print(f"New {name} written to {SETTINGS_FILE.name}")
    return hashlib.sha256(value.encode()).hexdigest()


def use_settings(args, image):
    TERRAFORM_SETTINGS.write_text(json.dumps({
        "profile": PROFILE, "region": REGION, "image": image, "model": args.model,
        "messages_per_day": args.messages_per_day, "access_sha256": secret("NOVA_ACCESS_CODE"),
        "supervisor_sha256": secret("NOVA_SUPERVISOR_TOKEN")}, indent=2), encoding="utf-8")


def upload_image(repository):
    """Build and push. Returns the name with the digest, which stands for exactly this image."""
    name = f"{repository}:{time.strftime('%Y%m%d-%H%M%S')}"
    # Lambda does not accept the extra "provenance" entry that Docker adds by default.
    run("docker", "build", "--platform", "linux/amd64", "--provenance=false", "--tag", name, ".")
    server = run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", capture_output=True).strip()
    # `docker login` fails on Windows: Amazon's password is too long for the password store there. So Docker gets
    # it in a file that exists only during the upload. It would expire after 12 hours anyway.
    login = base64.b64encode(f"AWS:{aws('ecr', 'get-login-password')}".encode()).decode()
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "config.json").write_text(json.dumps({"auths": {repository.split("/")[0]: {"auth": login}}}))
        run("docker", "--config", folder, "--host", server, "push", name)
    digests = json.loads(run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", name,
                             capture_output=True))
    return next(d for d in digests if d.startswith(repository))


def ask_a_question(url):
    """New permissions need some seconds until they work everywhere in AWS, so try for a while."""
    question, give_up = "How much does express shipping cost?", time.monotonic() + 90
    while True:
        try:
            start = time.perf_counter()
            reply = Nova(url, access_code=setting("NOVA_ACCESS_CODE"), timeout=70).login().say(question)["reply"]
            print(f"\nTest question: {question}\nNova, after {time.perf_counter() - start:.1f} s: {reply}")
            return
        except (ApiError, OSError) as e:
            if time.monotonic() > give_up:
                sys.exit(f"Nova does not answer: {e}\nLook at its log: "
                         f"aws logs tail /aws/lambda/nova --profile {PROFILE} --region {REGION}")
            time.sleep(5)


def deploy(args):
    check_sign_in()
    use_settings(args, image="none yet")
    approve = ["-auto-approve"] if args.yes else []
    terraform("init", "-input=false")
    # The place for the image has to exist before the image, and the image before everything else.
    terraform("apply", "-target=aws_ecr_repository.nova", "-auto-approve", capture_output=True)
    use_settings(args, upload_image(output("repository")))
    terraform("apply", *approve)
    if args.messages_per_day:
        ask_a_question(output("url"))
    show(args)


def show(args):
    print(f"""
Address:      {output("url")}
Chat with it: python run_agent.py chat --api {output("url")}
The access code (NOVA_ACCESS_CODE) and the supervisor's token are in the file .env.""")


def destroy(args):
    check_sign_in()
    terraform("destroy", *(["-auto-approve"] if args.yes else []))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Puts Nova on AWS, and takes it away again.")
    parser.add_argument("command", nargs="?", choices=("deploy", "show", "destroy"), default="deploy")
    parser.add_argument("--model", default=MODEL, help=f"Bedrock's name of the language model (default {MODEL})")
    parser.add_argument("--messages-per-day", type=int, default=MESSAGES_PER_DAY,
                        help=f"the limit for all customers together (default {MESSAGES_PER_DAY}); 0 switches Nova off")
    parser.add_argument("--yes", action="store_true", help="do not ask before Terraform changes something")
    args = parser.parse_args(argv)
    {"deploy": deploy, "show": show, "destroy": destroy}[args.command](args)


if __name__ == "__main__":
    main()
