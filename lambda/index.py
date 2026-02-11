import json
import logging

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event, context):
    """Simple Lambda handler deployed with Managed Instances (Capacity Provider)."""
    logger.info("Received event: %s", json.dumps(event))

    return {
        "statusCode": 200,
        "body": json.dumps({
            "message": "Hello from Lambda with Managed Instances!",
            "event": event,
        }),
    }
