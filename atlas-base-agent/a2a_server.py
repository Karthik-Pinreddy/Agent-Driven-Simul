from fastapi import HTTPException, Request
from google_a2a.common.server import A2AServer
from google_a2a.common.types import SendTaskRequest 
import logging
from starlette.responses import JSONResponse
from jwcrypto import jwk
import json,os
from starlette.requests import Request as StarletteRequest
from agent_base.utils.idp import validate_token
from jwcrypto.jwt import JWT
from urllib.parse import urlparse
from jwcrypto.common import JWException
from agent_base.utils.auth import AUTHORIZED_ROLE

logger = logging.getLogger(__name__)

PUBLIC_KEY_PATH = os.getenv("PUBLIC_KEY_PATH")
if not PUBLIC_KEY_PATH:
    raise RuntimeError("Missing PUBLIC_KEY_PATH environment variable.")

class BaseA2AServer(A2AServer):
    def __init__(self, agent_card, task_manager, host="localhost", port = None, include_query_handler=False,agent_url=None, plugin_type="agent"):
        super().__init__(agent_card=agent_card, task_manager=task_manager, host=host, port=port)

        with open(PUBLIC_KEY_PATH, "r") as f:
            key_data = json.load(f)
        self.agent_key_registry = {
        agent_id: jwk.JWK(**jwk_dict)
        for agent_id, jwk_dict in key_data.items()
        }
        self.agent_url = agent_url
        well_known_path = "/.well-known/agent.json" if plugin_type == "agent" else "/.well-known/ai-plugin.json"

        @self.app.route('/.well-known/ai-plugin.json', methods=['GET'])
        async def well_known(request: Request):
            return JSONResponse(content=self.agent_card.model_dump(), status_code=200)


        # Optional: /process_query route for agents with planning/supervision
        if include_query_handler:
            @self.app.route('/process_query', methods=['POST'])
            async def process_query(request: Request):
                try:
                    auth_header = request.headers.get("Authorization")
                    if not auth_header:
                        raise HTTPException(status_code=401, detail="Authorization header missing")
                    token = auth_header.replace("Bearer ", "").strip()
                    client_id = request.headers.get("Client-ID")
                    if not client_id:
                        raise HTTPException(status_code=400, detail="Client-ID header missing")
                    
                    # Extract session_id and user_id from headers
                    session_id = request.headers.get("Session-ID")
                    user_id_header = request.headers.get("User-ID")
                    
                    data = await request.json()
                    token_data = await validate_token(token, client_id)
                    claims = token_data.get("claims", {})
                    user_rbac = claims.get("roles", [])
                    app_id = claims.get("aud", "")
                    user_query = data.get("query")
                    user_id_jwt = claims.get("oid", [])
                    
                    # Prioritize user_id from header, fallback to JWT claims
                    user_id = user_id_header if user_id_header else user_id_jwt
                    
                    # Pass force_fresh if present, else default to False
                    force_fresh = data.get("force_fresh", False)
                    if not user_query:
                        return JSONResponse(content={"error": "Query is required"}, status_code=400)

                    print("\n[Breaking Down Query...]")
                    plan = await task_manager.agent.break_down_query(user_query, force_fresh=force_fresh, user_rbac=user_rbac, app_id=app_id, auth_header=auth_header, session_id=session_id, user_id=user_id)
                    print("[Generated Plan]:", plan)

                    print("\n[Sending Tasks to Supervisor Agent...]")
                    await task_manager.agent.prepare_for_supervisor(plan, goal=user_query, force_fresh=force_fresh, user_rbac=user_rbac,app_id=app_id,auth_header=auth_header,user_id=user_id,session_id=session_id)
                    print("[Tasks Sent to Supervisor Agent]")

                    return JSONResponse(content={"message": "Query processed successfully", "tasks": plan}, status_code=200)

                except Exception as e:
                    logger.error(f"[/process_query Error] {e}")
                    return JSONResponse(content={"error": str(e)}, status_code=500)
                
        @self.app.route("/task", methods=["POST"])
        async def task_compat_handler(request: Request):
            try:
                headers = request.headers
                auth_header = headers.get("authorization")
                client_id = headers.get("client-id")

                if not auth_header or not auth_header.startswith("Bearer "):
                    raise ValueError("Missing or malformed Authorization header")

                token = auth_header.split(" ", 1)[1].strip()
                if not client_id:
                    raise ValueError("Missing required Client-ID header")

                #  Step 1: Validate token
                token_data = await validate_token(token=token, client_id=client_id)
                logger.info(f" Token data: {token_data}")
                
                roles = token_data["claims"].get("roles", [])
                required_role = AUTHORIZED_ROLE

                if required_role not in roles:
                    logger.error(f" Role check failed: Required '{required_role}' not in {roles}")
                    raise HTTPException(status_code=403, detail="Role not available, don't have access to verify")

                #  Step 2: Parse request
                body = await request.json()

                task_id = body.get("task_id", "task_compat")
                input_data = body.get("input", {})
                query_text = input_data.get("ping", "SELECT 1")

                #  Step 3: Construct send_task
                send_task = SendTaskRequest(
                    id=task_id,
                    method="tasks/send",
                    params={
                        "id": task_id,
                        "message": {
                            "role": "user",
                            "parts": [{"type": "text", "text": query_text}]
                        }
                    }
                )

                #  Step 4: Call task manager
                result = await self.task_manager.on_send_task(send_task)

                return JSONResponse(content={
                    "task_id": task_id,
                    "result": result.result.status.message.parts[0].text
                })

            except Exception as e:
                logger.error(f" Exception in /task: {e}", exc_info=True)
                return JSONResponse(content={"error": str(e)}, status_code=500)

                
    async def _process_request(self, request: Request):
        try:
            # Step 1: Pass the prevalidation
            claims = await self.prevalidate_token(request)

            # Step 2: Check if claims is received
            if claims is None:
                return await super()._process_request(request)

            # Step 3: Create a modified request that returns decoded claims
            class ModifiedRequest(StarletteRequest):
                async def json(self_inner):
                    return claims

                async def body(self_inner):
                    return json.dumps(claims).encode("utf-8")

            modified_request = ModifiedRequest(request.scope, request.receive)

            # Step 4: Call the superclass method with the modified request 
            return await super()._process_request(modified_request)

        except Exception as e:
            return self._handle_exception(e)
        
    async def prevalidate_token(self, request: Request):
        body = await request.json()
        token = body.get("token")
        sender_agent = body.get("sender_agent")

        if not token:
            return None  # Token not present, let base class handle

        if not sender_agent:
            raise ValueError("Missing sender_agent_id in request body.")
        
        # Lookup public JWK for the agent
        jwk_obj = self.agent_key_registry.get(sender_agent)
        if not jwk_obj:
            raise ValueError(f"No public key registered for agent: {sender_agent}")
        
        try:
            jwt_token = JWT(jwt=token, key=jwk_obj)
            claims = json.loads(jwt_token.claims)
            receiver_agent_url = (
                claims.get("params", {})
                    .get("metadata", {})
                    .get("receiver_agent_url")
                )
            if self.normalize_url(receiver_agent_url) != self.normalize_url(self.agent_url):
                raise ValueError(f"Token intended for {receiver_agent_url}, not this agent ({self.agent_url}).")
            
            return claims
        except JWException as e:
            raise ValueError(f"Token validation failed: {str(e)}")
        
    def normalize_url(self, url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.hostname}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
 