"""Check the configured model connection without displaying credentials."""

import argparse
from dataclasses import replace
from urllib.parse import urlsplit

from openai import APIConnectionError, APIStatusError, APITimeoutError

from platform.agent.settings import AgentSettings
from platform.errors import RunnerError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check access to the configured model deployment.")
    parser.add_argument("--foundry-v1", action="store_true",
                        help="Probe a Foundry resource root using /openai/v1/ without changing the app configuration.")
    args = parser.parse_args(argv)
    try:
        settings = AgentSettings.load()
        if args.foundry_v1:
            endpoint = urlsplit(settings.endpoint)
            if (settings.provider != "openai_compatible" or not endpoint.hostname
                    or not endpoint.hostname.endswith(".services.ai.azure.com") or endpoint.path.rstrip("/")):
                print("The --foundry-v1 option requires an OpenAI-compatible Azure Foundry resource root.")
                return 2
            settings = replace(settings, endpoint=f"{endpoint.scheme}://{endpoint.netloc}/openai/v1/")
            print("Testing the Foundry /openai/v1/ endpoint; application configuration is unchanged.")
        else:
            print("Testing the application's effective model configuration.")
        with settings.client() as client:
            client.chat.completions.create(model=settings.model,
                messages=[{"role": "user", "content": "Reply with OK."}],
                max_completion_tokens=16, timeout=45)
        print("Success: the model service accepted the request.")
        return 0
    except RunnerError as error:
        print(f"Configuration error: {error}")
    except APIStatusError as error:
        status = error.status_code
        print(f"Model request failed: HTTP {status}.")
        if status in (401, 403):
            print("Check the API key and permissions; access was not confirmed.")
        elif status == 404:
            print("Check the endpoint and deployment name; this does not establish whether the key is valid.")
            if not args.foundry_v1:
                print("For an Azure Foundry resource root, retry with --foundry-v1.")
        elif status == 429:
            print("The service is rate-limiting the request; retry later.")
    except APITimeoutError:
        print("The model service timed out; access was not confirmed.")
    except APIConnectionError:
        print("Could not connect to the model service; check the network and endpoint.")
    except Exception:
        print("The model check failed unexpectedly; no provider error details were displayed.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())