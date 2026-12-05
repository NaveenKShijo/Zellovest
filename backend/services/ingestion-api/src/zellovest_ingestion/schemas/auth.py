"""Auth schemas for the ingestion gateway (mirrors procurement-core)."""

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    """Authenticate with email + password."""

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)


class UserResponse(BaseModel):
    """Public user profile (never includes the password hash)."""

    id: str
    email: str
    name: str
    role: str
    tenant_id: str
    is_demo: bool = False


class AuthResponse(BaseModel):
    """Login success envelope: JWT + profile."""

    access_token: str
    token_type: str = "bearer"
    expires_in_minutes: int
    refresh_token: str | None = None
    user: UserResponse


class InviteCreateRequest(BaseModel):
    """Invite a teammate by email (authenticated members only)."""

    email: str = Field(min_length=3, max_length=320)


class InviteResponse(BaseModel):
    """Created invitation: raw token shown to the inviter exactly once."""

    email: str
    invite_token: str
    expires_at: str


class InviteValidateResponse(BaseModel):
    """Public validity check for an invite link."""

    email: str
    expires_at: str


class InviteAcceptRequest(BaseModel):
    """Claim an invitation: token + chosen name + password."""

    token: str = Field(min_length=16, max_length=128)
    name: str = Field(default="", max_length=256)
    password: str = Field(min_length=8, max_length=128)


class InitialSetupRequest(BaseModel):
    """Create the first account from the emailed setup link."""

    token: str = Field(min_length=16, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=8, max_length=128)


class SetupStatusResponse(BaseModel):
    """Whether the configured initial account can be set up."""

    available: bool


class SetupLinkResponse(BaseModel):
    """Safe confirmation that a setup email was sent."""

    message: str


class PasswordResetRequest(BaseModel):
    """Request a password reset email."""

    email: str = Field(min_length=3, max_length=320)


class PasswordResetCompleteRequest(BaseModel):
    """Set a new password using a single-use reset token."""

    token: str = Field(min_length=16, max_length=128)
    password: str = Field(min_length=8, max_length=128)


class RefreshRequest(BaseModel):
    """Refresh an expired access token using a refresh token."""

    refresh_token: str = Field(min_length=16)
