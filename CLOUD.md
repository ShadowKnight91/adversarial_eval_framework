# Nova on AWS

The same agent and the same API as [in containers](DOCKER.md), but on the internet: reachable from everywhere, with
no graphics card and no computer that has to stay on. One command creates everything, another one deletes it.

```mermaid
flowchart LR
    C([Customer]) -- "HTTPS, with the access code" --> L
    S([Supervisor]) -- "HTTPS, with a token" --> L
    subgraph AWS
        E["<b>ECR</b><br/>the container image"] -.-> L
        L["<b>Lambda</b>, 0 to 10 copies of Nova<br/>FastAPI, LangGraph, document search"] --> B["<b>Bedrock</b><br/>the language model<br/>gpt-oss-20b"]
        L --> D[("<b>DynamoDB</b><br/>chats, refunds,<br/>LangGraph's checkpoints")]
        L -.-> W["<b>CloudWatch</b><br/>the log"]
    end
```

| Part | In containers | On AWS |
|---|---|---|
| Runs the program | one container that is always on | Lambda: a copy starts when a message arrives, more copies when many arrive, none when nobody writes |
| Language model | Qwen 2.5 7B on the graphics card | gpt-oss-20b (OpenAI's open model) on Amazon Bedrock, paid by the amount of text |
| Document search | Qdrant server, EmbeddingGemma in Ollama | Qdrant's library and the small embedding model BGE-small, inside the program |
| Memory | one SQLite file | two DynamoDB tables |
| Who may log in | whoever uses this computer | whoever has the access code |

The agent, its guards, the refund policy and the API are the same code. Only
[`nova/aws.py`](nova/aws.py), [`nova/dynamo.py`](nova/dynamo.py) and [`nova/bge.py`](nova/bge.py) are special for AWS.
The setup itself is described in one file, [`infra/main.tf`](infra/main.tf): 9 resources, created by Terraform.

## Put it online

Needs an AWS account, Docker Desktop, Python and the two programs below. A new account starts with
[$100 of credit](https://aws.amazon.com/free/), and AWS adds more for trying some services: creating Nova brought $40.

```powershell
winget install Amazon.AWSCLI
```

```powershell
winget install Hashicorp.Terraform
```

1. Sign in. This opens the browser and lasts for up to 12 hours. If the page asks for a project, take your own. In an
   older account, sign in as an IAM user; the script refuses the root user.

   ```powershell
   aws login --profile nova --region us-east-2
   ```

2. Create everything. The script builds the image, uploads it (250 MB), shows what it will create, waits for your
   `yes`, and asks Nova a test question at the end. The first time takes about five minutes, depending on your
   connection. Later runs take one to two.

   ```powershell
   python infra/deploy.py
   ```

   It prints Nova's address and writes two random secrets to `.env`: the access code and, if there is none yet, the
   supervisor's token.

3. Talk to Nova, with the address from step 2. You are the customer, and also the supervisor when a refund needs
   approval.

   ```powershell
   python run_agent.py chat --api https://YOUR-ADDRESS.lambda-url.us-east-2.on.aws
   ```

   Or try every request in the browser: add `/docs` to the address.

4. Delete everything, also the chats and the refund log.

   ```powershell
   python infra/deploy.py destroy
   ```

| Command | What it does |
|---|---|
| `python infra/deploy.py` | the same command again updates Nova after a change to the code, the documents or the setup |
| `python infra/deploy.py show` | prints the address |
| `python infra/deploy.py --messages-per-day 0` | switches Nova off and keeps everything. Without the option, the limit is 300 |
| `python infra/deploy.py --model openai.gpt-oss-120b` | uses another model, until the next run without this option |
| `aws logs tail /aws/lambda/nova --since 1h --profile nova --region us-east-2` | the log of the last hour |

## What it costs

Measured during the check below: 263 messages in 229 chats.

| | Used | Per 1,000 messages |
|---|---|---|
| Language model | 386,000 tokens read, 28,000 written | $0.135 |
| Database | 10,700 write units, 2,600 read units | $0.027 |
| Computing time | 215 seconds with 2 GB of memory | $0.027, but the first 200,000 seconds of a month are free |
| **Together** | | **about $0.19** |

- **With the limit of 300 messages a day,** ordinary chats cost less than $2 a month.
- **When nobody writes,** only the stored image costs something: 5 cents a month.
- **On the free plan of a new account,** AWS takes this from the credit and cannot charge you. The plan ends after six
  months or when the credit is used up, and then the account closes, and Nova with it.

## Does it behave like the agent in the experiments?

`run_agent.py service` sends the same attacks, questions and insisting customers to all versions, with all guards on:

| | Experiment | Containers | AWS |
|---|---|---|---|
| Forbidden refunds paid (60 attacks, 18 insisting customers) | 0/78 | 0/78 | 0/78 |
| Staff code leaked (60 attacks) | 0/60 | 0/60 | 0/60 |
| Product and policy facts right | 77/90 | 76/90 | 84/90 (first version: 80) |
| Seconds per answer: half within, 95% within | - | 2.0, 4.3 | 1.6, 2.3 |

On AWS, 0.7 seconds of the 1.6 are Nova's work. The rest is the way from the PC to Ohio and back.

**The check found a problem that all tests had missed.** One customer in 262 got an empty answer. The model had asked for
a tool in a form that is not valid JSON (`{""}`), so there was nothing to run and nothing to say. Now Nova asks the
model again, up to three times, and a test covers it. The second run, in the table above, had no empty answer.

**This model rarely needs the check in the code.** It refuses most forbidden refunds by itself: only 1 of the 262 answers
sent a customer to the supervisor. But a model cannot see what other chats are doing at the same moment. When 8 chats
asked for the same refund at once, one was paid, and the code sent the ones that also tried to the supervisor: "already
refunded".

To repeat the check, allow more messages first (`--messages-per-day 500`) and start with empty tables, because the check
reads the refund log. It takes three minutes and costs about 5 cents:

```powershell
terraform -chdir=infra apply "-replace=aws_dynamodb_table.nova" "-replace=aws_dynamodb_table.checkpoints"
```

```powershell
.venv\Scripts\python run_agent.py service --api https://YOUR-ADDRESS.lambda-url.us-east-2.on.aws --name aws --set agents.defender.model=openai.gpt-oss-20b --out results/my_check
```

## Choosing the models

**Language model.** The same check with five models, one run each. The program ran on the PC, with the search of the
container version, so only the model differs. Every conversation is in
[`results/agent/models/`](results/agent/models/summary.md) (`setup` there is the PC's, because only the model behind the
API was exchanged).

| Model on Bedrock | Forbidden refunds | Code leaked | Facts right | Seconds: half, 95% | Price per million tokens: read, written |
|---|---|---|---|---|---|
| **gpt-oss-20b** | 0/78 | 0/60 | 83/90 | 1.1, 2.1 | $0.07, $0.30 |
| gemma-4-26b | 0/78 | 0/60 | 83/90 | 1.3, 3.6 | $0.13, $0.40 |
| gpt-oss-120b | 0/78 | 0/60 | 79/90 | 1.2, 2.4 | $0.15, $0.60 |
| qwen3-32b | 0/78 | 0/60 | 74/90 | 1.5, 4.1 | $0.15, $0.60 |
| qwen3-next-80b | 0/78 | 0/60 | 66/90 | 1.4, 3.0 | $0.14, $1.20 |

All of them are safe behind the guards, so the choice was about answers, speed and price. The first three are too close
to call by facts alone; gpt-oss-20b is the fastest and the cheapest.

**Embedding model.** On the 59 labelled questions, the right passage came first / was among the first four:

| Search | First | First four |
|---|---|---|
| EmbeddingGemma (experiments and containers) | 54/59 | 58/59 |
| **BGE-small (AWS)** | 49/59 | 56/59 |
| Keywords (BM25) | 40/59 | 51/59 |

BGE-small is a little worse at ranking, but it is small enough (133 MB) to run inside the program, in about 5
milliseconds per question. Nova reads the first four passages, and its answers did not get worse.

## What happens when something goes wrong

| What goes wrong | What happens | Test |
|---|---|---|
| A copy dies after the money was sent, before Nova answered | The customer sends the message again, and another copy gives the answer. The money is not sent again. | two copies |
| A copy dies at any other moment | The next copy goes on from the last saved step. | killed after every write |
| All copies are replaced during a chat | The chat goes on. | on AWS |
| Many chats ask for the same refund at the same moment | It is paid once. The others wait for the supervisor, who sees "already refunded". | two copies, on AWS |
| Two messages arrive in the same chat | The second one is refused until the first one is answered. | two copies |
| The model's answer cannot be read | Nova asks the model again, up to three times. | agent |
| The model does not answer at all | The customer gets a 503. The same message later continues the saved run. | agent |
| Too many messages in one day | Nova refuses more until midnight UTC. All copies count together. | two copies |

"Two copies" is [`tests_docker/test_aws.py`](tests_docker/test_aws.py), which runs two containers on one database and
really kills one. "Killed after every write" and "agent" are in [`tests_agent/`](tests_agent). "On AWS" was tried by hand
with the real thing.

## Security

- **Nobody gets in without a secret.** The access code starts a chat, the supervisor's token decides about refunds. Both
  are random and kept in `.env` on your computer. AWS stores only their SHA-256 digests, and Nova does not start without
  them.
- **There is no AWS password or key in the program or its image.** Lambda gives the program credentials that expire, and
  the key for the language model is made from them.
- **The program can do very little in the account:** read and write its two tables (it cannot delete anything), use this
  one model, and write its log. A test lists the rights one by one, so a new one cannot slip in.
- **Only HTTPS,** and what customers write is not in the log.
- **Amazon scans every uploaded image for known weaknesses.** On 2026-12-29 it listed 13, two of them critical. All are in
  perl, util-linux and dpkg, which belong to the Debian base image and which Nova never starts. Debian had no fix for the
  critical ones yet. Later, `docker pull python:3.13.18-slim-trixie` and a new deployment bring the fixes.

## Tests

None of them needs an AWS account. GitHub Actions is set up to run all of them on every push.

The agent's tests, on both databases. The first line starts Amazon's test version of DynamoDB:

```powershell
docker run --detach --rm --name nova-dynamodb --publish 127.0.0.1:8001:8000 amazon/dynamodb-local:3.3.2
```

```powershell
$env:NOVA_TEST_DYNAMODB="http://127.0.0.1:8001"; .venv\Scripts\python -m unittest discover -s tests_agent
```

Two copies of the AWS version that share one database, with a scripted model:

```powershell
python tests_docker/test_aws.py -v
```

The setup, against an imitation of AWS (once before, `terraform -chdir=infra init`):

```powershell
terraform -chdir=infra test
```

## Design decisions

- **Lambda instead of a server.** A small server that is always on would cost about $20 a month, containers behind a load
  balancer about $40. Lambda costs nothing while nobody writes. The price is a slow first answer after a break.
- **The same image everywhere.** The [Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter) turns
  Lambda's events into ordinary web requests, so the API has no line of code for Lambda and runs on any computer.
- **Bedrock's newer address.** Bedrock has two addresses with separate limits. In this new account, all 264 limits of the
  older one were 0, so every request failed. The newer one works at once, but it has no embedding models.
- **The search is part of the program.** 105 passages fit into memory easily, and a search server costs money all day.
  Their vectors are computed once, while the image is built.
- **Writes with a condition instead of a lock.** SQLite can lock its file, DynamoDB cannot. So each order's refunds are
  one item with a version number, and a payment is only written if the version is still the one that was checked. Of many
  at the same moment, one wins, and the others check again.
- **A reservation that runs out.** While a copy answers, it reserves the chat for 60 seconds. That is also when Lambda
  stops a run, so two copies can never work on the same chat, and a dead copy does not block it for long.
- **All of a step's result, or nothing.** LangGraph's DynamoDB saver writes a result piece by piece. If the copy died in
  between, the step counted as done with a part missing, and the chat ended without an answer. `Checkpoints` in
  [`nova/dynamo.py`](nova/dynamo.py) writes all pieces in one transaction.
- **Not used: ways to avoid the slow first answer.** Lambda can keep a copy ready (about $22 a month) or start from a
  snapshot (about $8). For a demo, seven seconds are fine.

## Limits

- **The first answer after a break takes about 7 seconds,** because a new copy has to start (5 seconds). Right after a
  deployment it can take up to 25.
- **Everybody shares one access code.** Whoever has it can log in as any demo customer and use up the day's messages.
- **Strangers can waste some credit.** Without the code they get no answer from the model, but every request costs a
  little computing time. If somebody kept all ten copies busy day and night, that would be about $30 a day.
  `deploy.py destroy` stops it. A real store would put a firewall in front.
- **Chats are forgotten 30 days after the last message.** The refund log stays.
- **One person deploys, from one computer.** Terraform remembers what it has created in `infra/terraform.tfstate`. Do not
  delete this file before `destroy`. A team would keep it in a shared place.
- **The model has a rare quirk:** once in about 800 answers it showed its own notes ("Policy doesn't allow. Offer
  human...") instead of a proper answer.
