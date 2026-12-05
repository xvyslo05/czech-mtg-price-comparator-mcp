"""Request / response schemas for the email-password auth endpoints.

Kept separate from web/schemas.py (which holds API request bodies for
the shop-side tools) so auth doesn't bleed into the public API surface
docs more than it has to.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

# Pragmatic floor — NIST 800-63B says 8 is the minimum. Production
# deployments should layer on a breach-list check (HIBP) before
# accepting; tracked as a follow-up.
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 1024


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=PASSWORD_MAX_LENGTH)


class AuthenticatedUser(BaseModel):
    user_id: str
    email: str
    email_verified: bool


class VerifyConfirmRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class AccountProfile(BaseModel):
    user_id: str
    email: str
    email_verified: bool
    has_password: bool
    google_linked: bool
    created_at: datetime


class PasswordForgotRequest(BaseModel):
    email: EmailStr


class PasswordResetRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=PASSWORD_MAX_LENGTH)
    new_password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)


class AccountDeleteRequest(BaseModel):
    password: str | None = Field(default=None, max_length=PASSWORD_MAX_LENGTH)
