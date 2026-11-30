# Local Patient Reports

The app needs a patient report to run end to end. Patient reports are **not
committed** to this repo: they may contain sensitive health data, so
`samples/*.json` is gitignored.

For local development, place a report at `samples/IOM_KIT001.json`, configure
`MISTRAL_API_KEY` in the root `.env` file, then run `python local_server.py`
from the repository root. Open <http://127.0.0.1:8000> and enter `IOM_KIT001`.
This mode sends report details to the external Mistral API; only use real
patient reports if you are authorized to share that information with Mistral.
See the root README for details.

For AWS deployment, upload the report to the data bucket under the `patients/`
prefix:

```bash
aws s3 cp samples/IOM_KIT001.json s3://nutrigenie-data-<ACCOUNT_ID>/patients/IOM_KIT001.json
```

The JSON must include a `food_list` (`take`/`avoid` foods), plus `metadata`
fields used for calorie/macro calculations. Never commit or share real patient
reports.
