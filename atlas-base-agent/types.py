from typing import Optional
from pydantic import BaseModel

from google_a2a.common.types import (
    TaskSendParams,
    AgentCapabilities,
    AgentAuthentication,
    AgentSkill,
    AgentCard,
    AgentSkill,
    AgentCapabilities
)

class BaseAgentSkill(AgentSkill):
    None

class BaseAgentCapabilities(AgentCapabilities):
    None

class AgentAccess(BaseModel):
    accessGroup: str # Team Group name
    vnet: str # VPN details for ecosystem connection
    authentication_required: bool # Define if token authentication required else Access Group


class BaseAgentAuthentication(AgentAuthentication):
    None
    # iss : str
    # aud : str

class ServiceAuthentication(BaseModel):
    url : str
    token : str

class BaseAgentcard(AgentCard):
    visibility: AgentAccess # Mandatory field for defining Authentication
    services: Optional[ServiceAuthentication] = None  # Additonal Service Authentication
    authentication: Optional[BaseAgentAuthentication] = None

class authenticationConfig(BaseModel):
    scheme: str | None = None # Jwt or Okta or API
    credentials: str  | None = None # Token or Key
    usergroup: str  | None = None # Group of the user

class BaseTaskSendParams(TaskSendParams):
    # iss : str # Sender Agent
    # aud : str # Receiver Agent
    authentication: authenticationConfig


class TokenRequest(BaseModel):
    sender_agent: str
    token: str