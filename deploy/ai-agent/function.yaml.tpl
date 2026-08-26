# Sanitized configuration contract consumed by scripts/cloud/deploy_ai_agent.ps1.
name: wb-insight-ai-agent
runtime: python312
entrypoint: wb_insight.agent.handler.handler
service_account_id: ${AGENT_SERVICE_ACCOUNT_ID}
model_uri: ${AI_MODEL_URI}
responses_endpoint: ${AI_RESPONSES_ENDPOINT}
tool_gateway_base_url: ${TOOL_GATEWAY_BASE_URL}
max_model_rounds: ${MAX_MODEL_ROUNDS}
max_tool_calls: ${MAX_TOOL_CALLS}
resources:
  memory_mb: ${FUNCTION_MEMORY_MB}
  timeout_seconds: ${FUNCTION_TIMEOUT_SECONDS}
  provisioned_instances: 0
secret:
  id: ${EXISTING_AUTH_SECRET_ID}
  version_id: ${EXISTING_AUTH_SECRET_VERSION_ID}
  key: ${EXISTING_AUTH_SECRET_KEY}
  environment_variable: WB_TOOL_API_BEARER_TOKEN
