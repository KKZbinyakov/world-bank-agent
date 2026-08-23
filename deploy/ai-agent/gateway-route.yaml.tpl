# Merge this authenticated route into the existing Gateway specification before deployment.
/v1/agent/respond:
  post:
    operationId: respondWithWbInsightAgent
    security:
      - bearerAuth: []
    requestBody:
      required: true
      content:
        application/json:
          schema:
            type: object
            additionalProperties: false
            required: [message]
            properties:
              message:
                type: string
                minLength: 1
                maxLength: 8000
              conversation_id:
                type: string
              previous_response_id:
                type: string
    responses:
      "200":
        description: Deterministically verified analytical answer.
      "400":
        description: Invalid request.
      "401":
        description: Missing authentication.
      "403":
        description: Invalid authentication.
      "503":
        description: Agent or an upstream dependency is unavailable.
    x-yc-apigateway-integration:
      type: cloud_functions
      function_id: "${var.agent_function_id}"
      service_account_id: "${var.gateway_invocation_service_account_id}"
