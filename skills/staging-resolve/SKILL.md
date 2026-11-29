---
name: staging-resolve
description: Submit a reviewed Amplifier ACP Session setup request and prepare Unified external-agent settings for the accepted staging Instance.
---

# Attach Unified to a staging Resolve Instance

Use the reviewed staging HTTPS origin, project ID, setup request JSON, and a
stable local submission record path selected before submitting. Use the owned
staging project and its approved execution pool. The request must use the
`amplifier-acp-session` resolver and include the authorized repository,
immutable revision, checkout path, setup profile and any reviewed inputs.

On Linux or macOS, run the installed `amplifier-staging-resolve-acp` executable on the Unified host
under its OS user. Use the absolute path of that user's signed-in Azure CLI.
The executable acquires separate delegated access tokens for Resolve and ACA
Sandbox ingress. Keep tokens and discovered endpoints out of saved settings
and reports.

1. Submit the reviewed request once.

   ```sh
   amplifier-staging-resolve-acp --origin "$STAGING_ORIGIN" --project-id "$PROJECT_ID" \
     --azure-cli "$AZURE_CLI" submit --request "$REVIEWED_REQUEST" --record "$SUBMISSION_RECORD"
   ```

   Record the accepted Instance ID. If submission times out, returns an
   uncertain result, or the submission record exists without an Instance ID,
   reconcile through the project Instance inventory before any new submission.
   Keep the original record.

2. Observe the accepted Instance until Resolve verifies attachment readiness.

   ```sh
   amplifier-staging-resolve-acp --origin "$STAGING_ORIGIN" --project-id "$PROJECT_ID" \
     --azure-cli "$AZURE_CLI" observe "$INSTANCE_ID"
   ```

   Repeat observation while setup is progressing. A running state can precede
   attachment readiness. Inspect the same Instance after an attachment error.
   Stop at terminal failure or authorization refusal. A missing attachment
   operation is a deployment prerequisite failure.

3. Return the reported project-scoped Instance link and external-agent settings.
   Set the command to the absolute path of the installed executable if Unified
   runs with a different PATH. Save the entry in Unified's External agents
   settings. Open the same chat to resume its saved ACP session after detaching.
   Each launch discovers the current endpoint through Resolve. A lost ACP
   session requires explicit user action to start a new one.
