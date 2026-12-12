# Restaurant Reservations on AWS

**A concurrency-safe booking API with retry protection and automatic waitlist promotion.**

What happens when 120 customers try to book 100 places? This backend confirms
100 reservations and waitlists the remaining 20. MySQL transactions prevent
overbooking, idempotency keys prevent duplicate bookings on retries, and a
cancellation gives the freed place to the earliest active waiter.

Built with **Python · AWS Lambda · API Gateway · RDS MySQL · AWS SAM**.
Each reservation represents **one place** in a dinner slot. The seeded capacity
is 100; it is not a limit on requests or waitlist size.

## Highlights

| Capability | Implementation |
| --- | --- |
| Concurrent booking | InnoDB transactions and a dinner-slot row lock |
| Retry-safe requests | Optional idempotency key enforced by a unique database constraint |
| Waitlist and cancellation | Sequential tickets, FIFO promotion and repeat-safe cancellation |
| Private database access | VPC-attached Lambdas, security groups and TLS |
| Reproducible deployment | SAM template and CloudFormation stack |
| Verification | Local regression tests and live API-to-database checks |

### Verified results

The local regression suite passed **21 tests**. A live AWS lifecycle run on
**12 December 2026** also verified:

| Scenario | Observed result |
| --- | --- |
| 120 booking requests, 8 workers, 100 places | 100 confirmed, 20 waitlisted, no unexpected request failures |
| 8 simultaneous matching requests with one key | One new reservation; all responses matched |
| Existing key with different booking details | HTTP 409; database unchanged |
| Confirmed cancellation | First active waiter promoted; confirmed count stayed at 100 |
| Repeated cancellation | No extra promotion or counter change |
| Waitlisted cancellation and subsequent booking replay | No capacity change or reactivation |
| Cancellation with nobody waiting | Place released |

These are correctness results for the demonstrated workload, not maximum
throughput or latency measurements. Responses were compared with saved MySQL
rows and counters, not just HTTP status codes. Arrival order does not guarantee
booking order.

**Explore:** [Architecture](#architecture) · [Deploy](#get-started) ·
[Verify](#verify-on-aws) · [API](#api) · [Transactions](#transaction-design) ·
[Local development](#local-development) · [Files](#project-layout) ·
[Teardown](#teardown) · [Scope](#scope-and-limitations)

## Architecture

```mermaid
flowchart LR
    Client["Client / test scripts"] -->|"HTTPS + SigV4 for writes"| API["API Gateway HTTP API"]
    subgraph VPC["VPC - two private subnets"]
        Booking["Reservations Lambda"]
        Setup["Database setup Lambda"]
        DB[("Private RDS MySQL")]
        Booking -->|"TLS / 3306 - app user"| DB
        Setup -->|"TLS / 3306 - admin user"| DB
    end
    API --> Booking
    Developer["Developer / test driver"] -->|"Direct invocation"| Setup
    Secrets["Secrets Manager"] -.->|"Resolved at deployment"| Booking
    Secrets -.->|"Admin and app credentials"| Setup
    Booking -.-> Logs["CloudWatch Logs"]
    Setup -.-> Logs
```

| Technology | Role |
| --- | --- |
| API Gateway HTTP API | Exposes the routes; requires IAM authorization for POST and DELETE |
| Python 3.13 + PyMySQL | Validates input and runs parameterized SQL transactions over TLS |
| RDS MySQL 8.4 | Stores dinner slots, reservations and idempotency keys |
| VPC and security groups | Keep MySQL private; allow port 3306 only from the Lambda security group |
| Secrets Manager | Holds the RDS-managed admin password and a separate generated app password |
| CloudWatch Logs | Stores function logs with seven-day retention |
| SAM, CloudFormation and S3 | Build, deploy and store deployment artifacts |
| Docker Compose | Runs a separate local MySQL database for development |
| boto3 / botocore | Discover AWS resources, invoke setup and sign API requests |
| Faker, python-dotenv, mysql-connector-python | Generate demo names and support local configuration/seeding |

The VPC uses `10.40.0.0/16`, with subnets `10.40.1.0/24` and
`10.40.2.0/24` in different availability zones. Neither assigns public IPs.
RDS is private and **single-AZ**: two subnets do not mean database replication.
No NAT gateway is defined in the template.

CloudFormation resolves secret references into Lambda environment variables at
deployment. The booking function does not fetch a secret on every request.
Both Lambda packages include the RDS CA certificate bundle.

### Deployment pipeline

```mermaid
flowchart LR
    Source["Python + requirements + template"] --> Build["sam build"]
    Build --> Deploy["sam deploy / S3 artifacts"]
    Deploy --> Stack["CloudFormation resources"]
    Stack --> Setup["Invoke setup Lambda"]
    Setup --> Ready["Tables + demo slot + app permissions"]
    Ready --> Test["Signed API and database checks"]
```

SAM and the setup function are not steps in every customer's booking request.

## Get started

Commands use **Windows PowerShell**, run from the repository root.

### 1. Prepare your environment

Install **Python 3.13**, **AWS SAM CLI** and **AWS CLI v2**. Authenticate using
your preferred AWS profile or SSO session, then check the account and tools:

```powershell
aws sts get-caller-identity
sam --version
python --version

python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r scripts/requirements.txt -r src/reservations/requirements.txt
```

The saved defaults are stack `restaurant-reservations-aws` in
`ap-southeast-2` (Sydney). To use a named profile, set it before running SAM,
AWS CLI or the Python scripts:

```powershell
$env:AWS_PROFILE = 'your-profile-name'
```

Your identity needs permission to deploy the stack and its resources. Verification
also needs CloudFormation read access, `lambda:InvokeFunction` on the setup
function and `execute-api:Invoke` on the POST and DELETE routes. Scripts use
the normal boto3 credential chain; no AWS credentials are embedded in code.

Docker Desktop is needed only for the [local workflow](#local-development).
AWS deployment does not depend on the local database or its environment file.

### 2. Build and deploy

```powershell
sam validate --lint
sam build
sam deploy
```

Review the change set and confirm deployment. SAM reads the saved settings in
[samconfig.toml](./samconfig.toml), including artifact storage and the IAM
capability acknowledgement. Wait for deployment to finish before proceeding.
Provisioning RDS can take several minutes. This creates billable AWS resources.

### 3. Initialize the cloud database

Deployment creates the setup Lambda but **does not invoke it automatically**.
Discover its generated name and invoke it with an empty JSON object:

```powershell
$setupFunction = aws cloudformation describe-stack-resource `
  --stack-name restaurant-reservations-aws `
  --logical-resource-id DatabaseSetupFunction `
  --region ap-southeast-2 `
  --query "StackResourceDetail.PhysicalResourceId" `
  --output text

aws lambda invoke `
  --function-name $setupFunction `
  --region ap-southeast-2 `
  --cli-binary-format raw-in-base64-out `
  --payload '{}' `
  setup-result.json

Get-Content setup-result.json
```

Check that the invocation has **no `FunctionError`** and the file contains
`"booking_user_verified": true`. A successful invocation status alone does
not prove that the function completed successfully.

Setup creates the tables, seeds `2030-01-01 19:00:00` with capacity 100, and
configures the TLS-required app user. Reruns preserve reservations and slot
counters. Invoke setup again after deploying database-permission updates,
including the idempotency and cancellation features.

### 4. Check the endpoint

```powershell
$healthUrl = aws cloudformation describe-stacks `
  --stack-name restaurant-reservations-aws `
  --region ap-southeast-2 `
  --query "Stacks[0].Outputs[?OutputKey=='HealthUrl'].OutputValue | [0]" `
  --output text

Invoke-RestMethod -Uri $healthUrl
```

Expected response: `{"status":"ok"}`. This checks the API, **not database
connectivity**; the booking tests below check the database path.
The other output, `DatabaseHost`, is a private MySQL hostname, not a web URL.

## Verify on AWS

The scripts discover the endpoint, sign requests using AWS SigV4, and compare
responses with saved records through the setup Lambda. The laptop never connects
directly to private RDS.

### Smoke: request handling

```powershell
./.venv/Scripts/python.exe scripts/load_test.py smoke
```

Checks a valid booking (`201`), an empty name (`400`), and a missing slot
(`404`). It verifies the successful reservation in MySQL.

### Burst: 120 requests for 100 places

```powershell
./.venv/Scripts/python.exe scripts/load_test.py burst
```

Sends 120 requests using eight workers against a fresh slot. Passing requires
100 confirmed, 20 waitlisted, tickets 1-20, no unexpected failures, and matching
database records and counters. `--workers` accepts values from 2 to 32.

### Lifecycle: retries, cancellation and promotion

```powershell
./.venv/Scripts/python.exe scripts/check_lifecycle.py
```

This is the complete demonstration. It creates its own slots; no manual slot ID
or preceding burst run is required. Expected success output includes:

```text
PASS: 120 requests -> 100 confirmed, 20 waitlisted
PASS: 8 matching requests -> one reservation, ticket 21
PASS: different booking with the same key -> 409
PASS: confirmed cancellation -> first waiter promoted, 100 still confirmed
PASS: repeated cancellation -> no extra promotion
PASS: waiter cancellation and booking replay -> no reactivation
PASS: cancellation with nobody waiting -> place freed
All AWS lifecycle checks passed. Test slots are retained for inspection.
```

Each run uses isolated demo slots and retains its records for inspection; existing
customer slots are not modified. Tests make real AWS calls and incur normal
service usage. Both scripts accept `--region` and `--stack-name`.

### Inspect the records yourself

In **AWS Console → Lambda**, open this stack's `DatabaseSetupFunction` and
create a test event using a slot ID printed by your verification run:

```json
{"action": "inspect_test_slot", "slot_id": 13}
```

Replace `13` with your actual slot ID. The result contains slot capacity,
confirmed count, next waitlist ticket, and reservation IDs, statuses and original
tickets. This is a direct IAM-authorized Lambda invocation, not a public route.

## API

| Method | Route | Authorization | Success |
| --- | --- | --- | --- |
| GET | `/health` | None | `200` |
| POST | `/reservations` | IAM / SigV4 | `201`, including matching replays |
| DELETE | `/reservations/{reservation_id}` | IAM / SigV4 | `200`, including repeated cancellation |

### Create a reservation

This illustrates the request shape. Actual writes must also be SigV4-signed;
the verification scripts handle signing.

```http
POST /reservations
Content-Type: application/json
Idempotency-Key: booking-7c29b3

{"slot_id": 1, "customer_name": "Asha"}
```

Example responses (IDs are illustrative):

```json
{"reservation_id": 42, "slot_id": 1, "status": "confirmed"}
```

```json
{"reservation_id": 142, "slot_id": 1, "status": "waitlisted", "queue_number": 1}
```

- Slot IDs must be positive unsigned BIGINT integers. Names are trimmed and must
  contain 1-120 characters after trimming.
- Keys are optional, case-sensitive and unique across the application's
  reservations: 1-255 printable ASCII characters, without spaces.
- Same key and same slot/trimmed name returns the original booking result.
  Different details with that key return `409 Conflict`.
- Keys do not expire. Replays return the **original creation response**, not
  current status, even after cancellation or promotion. They never reactivate
  cancelled reservations. Use a new key for a genuinely new booking.
- Without a key, each POST creates a new booking; names are not deduplicated.

### Cancel a reservation

```http
DELETE /reservations/42
```

No body is needed. Example response:

```json
{"reservation_id": 42, "slot_id": 1, "status": "cancelled"}
```

The row is retained with status `cancelled`. Invalid input returns `400`;
a missing slot or reservation returns `404` for its respective operation.
Unsigned writes are rejected by API Gateway before Lambda runs.

## Transaction design

### Booking and retry flow

```mermaid
flowchart TD
    Input["Validate request and optional key"] --> Saved{"Existing key?"}
    Saved -->|"Matching payload"| Replay["Return original 201 response"]
    Saved -->|"Different payload"| Conflict["409 Conflict"]
    Saved -->|"No / key omitted"| Lock["Lock dinner slot: SELECT FOR UPDATE"]
    Lock --> Capacity{"Place available?"}
    Capacity -->|"Yes"| Confirm["Increment confirmed count"]
    Capacity -->|"No"| Wait["Allocate next waitlist ticket"]
    Confirm --> Insert["Insert reservation with optional unique key"]
    Wait --> Insert
    Insert --> Commit["Commit counter and reservation together"]
    Insert -->|"Concurrent duplicate key"| Undo["Roll back; read winner; replay or conflict"]
```

For one slot, the transaction holding its row lock decides availability before
another can update it. The unique key is the final safeguard if two retries both
initially see no saved booking, including requests targeting different slots.
The losing insert rolls back its counter change before replay. Other database
failures also roll back the transaction.

### Cancellation flow

```mermaid
flowchart TD
    Find["Find reservation; lock dinner slot"] --> Read["Read and lock current status"]
    Read --> Status{"Reservation status"}
    Status -->|"Already cancelled"| Unchanged["Return 200 without further changes"]
    Status -->|"Waitlisted"| Cancel["Mark cancelled"]
    Status -->|"Confirmed"| Waiting{"Active waiter?"}
    Waiting -->|"Yes"| Promote["Promote earliest ticket; count unchanged"]
    Waiting -->|"No"| Free["Decrease confirmed count"]
    Promote --> Cancel
    Free --> Cancel
    Cancel --> Commit["Commit all changes; return 200"]
```

Booking and cancellation take the **same slot lock**, so new arrivals cannot take
a freed place ahead of an existing waiter. Repeated cancellations cannot release
another place or promote another customer. A failure rolls back all changes,
including any promotion.

Foreign keys link reservations to slots; checks protect capacity counters; unique
constraints protect waitlist tickets and idempotency keys. Tickets are never
renumbered or reused. Promoted/cancelled rows retain their original ticket, but
only `waitlisted` rows participate in the active queue. `queue_number` is an
original ticket number, not a live count of people ahead.

## Local development

Local MySQL and RDS are separate; deployment does not copy local rows to AWS.
These instructions do not start a local HTTP server: handler tests invoke Python
directly, and integration tests call the database functions.

<details>
<summary><strong>Run MySQL and the regression suite locally</strong></summary>

### 1. Start the database

Start Docker Desktop. Complete the Python dependency installation above, then
generate local passwords only if an environment file does not already exist:

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    (Get-Content -LiteralPath '.env.example') `
        -replace '^DB_PASSWORD=$', ('DB_PASSWORD=' + [guid]::NewGuid().ToString('N')) `
        -replace '^MYSQL_ROOT_PASSWORD=$', ('MYSQL_ROOT_PASSWORD=' + [guid]::NewGuid().ToString('N')) |
        Set-Content -LiteralPath '.env' -Encoding Ascii
}

docker compose up -d --wait
docker compose ps
```

Expect `mysql` to be healthy. Windows connects to `127.0.0.1:3307`, mapped
to port 3306 inside the container. A named volume retains data. Keep the existing
passwords with that volume: changing the environment file does not change users
already initialized in MySQL.

### 2. Apply the schema and seed a slot

```powershell
docker compose exec -T mysql sh -c 'export MYSQL_PWD=$MYSQL_PASSWORD; exec mysql -u $MYSQL_USER $MYSQL_DATABASE < /schema.sql'
./.venv/Scripts/python.exe scripts/seed.py
```

Compose mounts the SQL file; the command above actually executes it. A fresh
database produces a seed result like:

```text
Slot 1 | 2030-01-01 19:00:00 | capacity 100 | confirmed 0 | next waitlist number 1
```

The unique start time allows repeat setup without resetting slot counters.

### 3. Run tests

```powershell
$env:RUN_MYSQL_TESTS = '1'
./.venv/Scripts/python.exe -m unittest discover -s tests -v
Remove-Item Env:RUN_MYSQL_TESTS
```

Expected: **21 passing tests** (10 API-level and 11 MySQL integration tests).
Coverage includes concurrent retries, cross-slot conflicts, FIFO promotion,
repeated cancellation, booking/cancellation races and simulated-failure rollback.
Tests create their own slots and remove only their test rows afterwards.

For API-level checks without MySQL:

```powershell
./.venv/Scripts/python.exe -m unittest discover -s tests -p test_reservations.py -v
```

### 4. Inspect and stop

```powershell
'SELECT id, starts_at, capacity, confirmed_count, next_waitlist_order FROM dinner_slots ORDER BY id;' |
    docker compose exec -T mysql sh -c 'export MYSQL_PWD=$MYSQL_PASSWORD; exec mysql -u $MYSQL_USER $MYSQL_DATABASE'

docker compose stop mysql
```

</details>

## Project layout

| Location | Purpose |
| --- | --- |
| [template.yml](./template.yml) | Routes, functions, networking, RDS, secrets and log groups |
| [samconfig.toml](./samconfig.toml) | SAM deployment defaults |
| [src/reservations/app.py](./src/reservations/app.py) | HTTP routing, validation and JSON responses |
| [src/reservations/db.py](./src/reservations/db.py) | Booking, retry and cancellation transactions |
| [src/db_setup/setup_db.py](./src/db_setup/setup_db.py) | Cloud database setup and privileged test-slot actions |
| [Local schema](./sql/schema.sql) / [cloud schema](./src/db_setup/schema.sql) | Table definitions; keep both copies aligned |
| [compose.yml](./compose.yml) / [.env.example](./.env.example) | Local MySQL and placeholder configuration |
| [scripts/seed.py](./scripts/seed.py) | Repeatable local dinner-slot seed |
| [scripts/load_test.py](./scripts/load_test.py) | Signed smoke/burst requests and database comparison |
| [scripts/check_lifecycle.py](./scripts/check_lifecycle.py) | Complete live AWS lifecycle demonstration |
| [tests/](./tests/) | API tests and opt-in InnoDB regression tests |

## Teardown

A portfolio project does not need to remain deployed permanently. After saving
your demo evidence, remove the deployment:

```powershell
sam delete --stack-name restaurant-reservations-aws --region ap-southeast-2
```

Review the prompts and confirm removal of this application's deployment artifacts.
Wait for successful stack deletion. **The template deletes RDS and its saved
reservations**; export anything you need first. Check for leftover snapshots,
retained backups, deployment objects or manually created resources rather than
assuming every billable item was removed.

Stopping RDS is only a temporary cost reduction: storage remains billable and AWS
automatically restarts a stopped instance after seven days. RDS, stored secrets,
logs and S3 artifacts can incur charges while retained; API Gateway and Lambda
also have usage-based charges. Account allowances and credits vary. Check AWS
Billing for actual charges.

To recreate the project, repeat **build → deploy → initialize → verify**. Addresses
may change; the scripts rediscover them. Cloud deletion leaves local source code
intact, but deployment does not restore deleted reservations.

## Scope and limitations

- This is a backend for **trusted IAM callers**, not a public customer app.
  Anyone authorized for DELETE can cancel a reservation by ID; customer accounts
  and per-customer ownership checks are not implemented.
- Each booking consumes one place. Party-size allocation, payments, notifications
  and a frontend are outside the current scope.
- There is no public status-lookup or slot-management API. The setup Lambda
  provides privileged demo setup and inspection actions.
- RDS is single-AZ. CI/CD, dashboards, alarms and production-scale performance
  tuning are future extensions, not current claims.
- Keep real environment files, credentials, virtual environments, build folders
  and generated invocation output such as `setup-result.json` out of commits.
  Use [.env.example](./.env.example) for placeholder values.

