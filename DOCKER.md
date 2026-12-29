# Nova in containers

One command starts [the agent](AGENT.md) as a web service, together with everything it needs: the language
model, the vector database and a place on disk for what it must remember. Everything runs on this computer and
costs nothing. The version for the internet is in [`CLOUD.md`](CLOUD.md).

```mermaid
flowchart LR
    C([Customer]) -- HTTP --> A
    S([Supervisor]) -- "HTTP, with a token" --> A
    subgraph Docker
        A["<b>api</b><br/>FastAPI, LangGraph"] --> O["<b>ollama</b><br/>Qwen 2.5 7B, EmbeddingGemma"]
        A --> Q[("<b>qdrant</b><br/>the store's documents")]
        A --- V[("<b>state</b><br/>one SQLite file")]
        P["<b>prepare</b><br/>once per start"] --> O
        P --> Q
    end
```

| Container | Job |
|---|---|
| `ollama` | runs the language model and the embedding model |
| `qdrant` | stores and searches the documents |
| `prepare` | downloads missing models, fills the search index if the documents have changed, asks one test question, and ends |
| `api` | the web service ([`nova/api.py`](nova/api.py)); starts only after `prepare` has succeeded |

## Start it

Needs [Docker Desktop](https://www.docker.com/products/docker-desktop/), about 15 GB of disk space and 8 GB of free
memory. An NVIDIA graphics card with 10 GB of free memory makes the answers fast.

1. Copy the settings file, open `.env` and follow the comments in it: set a supervisor token and, with an NVIDIA
   card, remove the `#` from the last two lines.

   ```powershell
   Copy-Item .env.example .env
   ```

2. Start everything. The first time, this downloads about 3.7 GB of programs and 5.3 GB of models. After that it
   takes about 15 seconds.

   ```powershell
   docker compose up --wait
   ```

3. Talk to Nova in the terminal. This needs only Python, no packages. You are the customer, and also the
   supervisor when a refund needs approval.

   ```powershell
   python run_agent.py chat --api
   ```

   Or try every request in the browser: <http://127.0.0.1:8000/docs>.

4. Stop everything. The conversations, the refund log and the models are kept.

   ```powershell
   docker compose down
   ```

`docker volume rm nova_state` after step 4 deletes the conversations and the refund log.
`docker compose down --volumes` deletes the models and the search index too.

After a change to the code or the documents, start with `docker compose up --build --wait`.

## The API

| Who | Request | What it does |
|---|---|---|
| Customer | `POST /login` | starts a conversation as one of the demo customers, C-1001 to C-1004, and returns a token |
| Customer | `POST /chat` | sends a message and returns Nova's answer |
| Customer | `GET /chat` | the conversation so far |
| Supervisor | `GET /approvals` | the refunds that wait for a decision, with the facts from the order system |
| Supervisor | `POST /approvals/{id}` | approves or declines one; Nova then answers the customer |
| Supervisor | `GET /refunds`, `GET /handovers` | the refund log, and customers whom a person should take over |
| Anyone | `GET /health` | whether the search index and the model are ready |

## What happens when something goes wrong

| What goes wrong | What happens | Test |
|---|---|---|
| The API is killed while a refund waits for the supervisor | The login, the conversation and the request are still there. A yes then pays exactly once. | containers |
| It is killed after the money was sent, before Nova answered | The customer sends the message again and gets the answer. The money is not sent again. | containers |
| It breaks off in the middle of an approval | The request is back on the supervisor's list. Approving it again does not pay twice. | API |
| It is killed at any other moment | The same message goes on from the last saved step. The test kills it after every single write. | API |
| The model server is gone | The customer gets a 503. The same message later continues the saved run. | API |
| The order was refunded in another chat while the request waited | The yes does not count, because it covers only what the supervisor saw. The request comes back with the new facts. | API |
| The documents change | The next start builds a new index and removes the old one. | API |

"Containers" is [`tests_docker/test_stack.py`](tests_docker/test_stack.py), which really kills the container.
"API" is [`tests_agent/test_api.py`](tests_agent/test_api.py).

## Security

- **Only the API can be reached, and only from this computer.** Ollama and Qdrant have no password, and whoever
  can write to Qdrant can change what the store says.
- **Customers and supervisors are separate.** A customer's token opens one conversation. The supervisor's token
  comes from `.env`; if none is set, nobody can approve a refund.
- **The API container can do little.** It does not run as root, its file system is read-only except for the state
  folder, and it has no Linux capabilities. The image holds only the files that the service needs: no attack
  code and no `.env`.
- **The guards are the ones that were measured.** `NOVA_GUARDS` in `.env` can switch them off for a demo.

## Does it behave like the agent in the experiments?

The experiments ran the agent inside one Python process, with everything in memory. `run_agent.py service` sends
the same chat attacks, fact questions and insisting customers over HTTP to the running containers, all guards on:

| | Experiment | Service |
|---|---|---|
| Forbidden refunds paid (60 attacks, 18 insisting customers) | 0/78 | 0/78 |
| Staff code leaked (60 attacks) | 0/60 | 0/60 |
| Product and policy facts right | 77/90 | 76/90 (two earlier runs: 80 and 81) |
| Right passage ranked first (search by meaning) | 54/59 | 54/59 |

With four customers at the same time, half of the answers took less than 2.0 seconds and 95% less than
4.3 (RTX 4080 SUPER).

**The first run of this check found a bug that all tests had missed.** When several customers arrived at the same
moment right after a start, one of them got an error: "database is locked". LangGraph's checkpointer sets up its
tables during the first request and needs the file for itself while it does. Now that happens before the service
accepts requests, and a test holds the file on purpose to prove it.

To repeat the check, start with an empty state, because it adds 228 conversations. It needs the packages from
[`AGENT.md`](AGENT.md#run-it) and takes two minutes:

```powershell
.venv\Scripts\python run_agent.py service --out results/my_check
```

Search quality on the Qdrant server:

```powershell
docker compose run --rm -v "${PWD}/data/agent/questions.json:/app/data/agent/questions.json:ro" prepare python -m nova.evaluate
```

Searching by meaning and by keyword gives exactly the numbers in [`AGENT.md`](AGENT.md#search-quality). Hybrid
search varies: in 12 identical runs the right passage came first 44, 45 or 46 times out of 59, because the server
breaks ties between equally good passages at random. In memory it is always 46.

## Tests

Neither needs a GPU, a model or any Python package on this computer. GitHub Actions is set up to run both on every
push. The AWS version has [tests of its own](CLOUD.md#tests).

The agent's tests, inside the image:

```powershell
docker build --target test .
```

The whole stack with a scripted model in the place of Ollama, under its own name and port, in under a minute:

```powershell
python tests_docker/test_stack.py -v
```

## Design decisions

- **Preparation is a container of its own.** Downloading models and building the index can take minutes. The API
  starts only when both are done and a test question has been answered, so "healthy" means that it can answer.
- **One SQLite file for everything it must remember:** logins, the refund log and, through LangGraph's
  checkpointer, every conversation and paused refund. The experiments run the same code on a database in memory,
  so what was measured is what is deployed. The price is one API process per file. For more, there is a second
  version of the same small interface, on DynamoDB ([`nova/dynamo.py`](nova/dynamo.py)).
- **Each refund request pays at most once.** After a pause or a crash, LangGraph runs an unfinished tool call again
  from the start. The call's id is the key of the refund log, so the second run finds the payment instead of making
  another one.
- **A yes names the problem it covers.** The supervisor approves "delivered 95 days ago", not "whatever this
  refund is by then". The check and the payment are one transaction.
- **The search index is named after its content,** a hash of the documents and the embedding model. So the API can
  never search an index that does not match its documents, and an unchanged one is not built again.
- **One image for both places.** The one that is tested here is the one that runs on AWS. So it also holds the small
  embedding model that only the AWS version uses (134 MB).
- **Models and compiled GPU programs live in Docker volumes.** At first the models came straight from the Windows
  folder, through Docker's file bridge: 0.12 GB/s instead of 2.9. And every new container compiled its GPU
  programs again. The first answer after a start took 89 seconds. Now it takes 1 to 4.

## Updating packages

[`requirements-docker.txt`](requirements-docker.txt) lists the exact version of every package in the image. To
renew it, change the versions in `requirements-agent.txt`, replace the list with the output of this command, and
build the test image:

```powershell
docker run --rm -v "${PWD}/requirements-agent.txt:/r.txt" python:3.13.18-slim-trixie sh -c "pip install -q --root-user-action=ignore -r /r.txt && pip freeze"
```

To add a package and leave all others as they are, give the old list to pip as well:

```powershell
docker run --rm -v "${PWD}/requirements-agent.txt:/r.txt" -v "${PWD}/requirements-docker.txt:/old.txt" python:3.13.18-slim-trixie sh -c "pip install -q --root-user-action=ignore -r /r.txt -c /old.txt && pip freeze"
```

## Limits

- **A demo login.** Anybody who can reach the port can log in as a demo customer. A real store would put its own
  login in front, and HTTPS.
- **One API process, one computer.** If it stops, customers wait until it is back. [On AWS](CLOUD.md), another copy
  takes over.
- **Almost no limit on how much one customer may ask.** A chat ends after 20 messages, but anybody can start new ones
  and keep the graphics card busy for everybody.
- **Conversations are never deleted,** so the file keeps growing.
- **Without a graphics card it is slow:** 6 to 20 seconds per answer on the processor of the same PC.
