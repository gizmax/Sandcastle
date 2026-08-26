/**
 * MongoDB connector - RETIRED in 0.48.
 *
 * ---------------------------------------------------------------------------
 * WHY THIS IS RETIRED
 *
 * Every function below was written against the MongoDB Atlas Data API
 * (https://data.mongodb-api.com/app/data-api/endpoint/data/v1). MongoDB
 * deprecated that API together with the whole Atlas App Services platform and
 * shut it down on 2025-09-30. The host no longer serves the endpoints, so the
 * connector could not have worked at any point after that date regardless of
 * configuration. There is no drop-in HTTP replacement: MongoDB's guidance is to
 * talk to the cluster with a real driver.
 *
 * WHAT REVIVING IT TAKES
 *
 * Rewrite against the `mongodb` npm driver (MongoClient over a mongodb+srv://
 * connection string) and change the credential contract from
 * TOOL_MONGODB_URI + TOOL_MONGODB_API_KEY to a single connection-string
 * secret. That adds a runtime npm dependency, which the connector layer has so
 * far avoided everywhere except browser.mjs (playwright), so it is a deliberate
 * decision rather than a mechanical port. The original Data API implementation
 * is preserved in git history at the commit that introduced this header.
 *
 * The functions are kept, with their original signatures, so that a workflow
 * referencing mongodb fails with the explanation below instead of "unknown
 * tool" or a confusing network error mid-run.
 * ---------------------------------------------------------------------------
 */

const UNAVAILABLE =
  "connector 'mongodb' is unavailable: it targets the MongoDB Atlas Data API, "
  + "which MongoDB shut down on 2025-09-30 along with Atlas App Services. "
  + "Reviving it requires a rewrite onto the mongodb npm driver; "
  + "see docs/design/048-connectors.md";

// Throws at call time, never at import time: CI imports every connector module
// to catch structural breakage, and that check must stay green.
function unavailable() {
  throw new Error(UNAVAILABLE);
}

export async function find_documents(_database, _collection, _filter = {}, _limit = 20) {
  unavailable();
}

export async function insert_document(_database, _collection, _document) {
  unavailable();
}

export async function update_document(_database, _collection, _filter, _update) {
  unavailable();
}

export async function aggregate(_database, _collection, _pipeline) {
  unavailable();
}

// CLI dispatch
if (process.argv[1]?.endsWith("mongodb.mjs")) {
  console.error(`Error: ${UNAVAILABLE}`);
  process.exit(1);
}
