from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class EventPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    slug: str
    is_active: bool
    uploads_enabled: bool
    created_at: datetime


class PhotoPublic(BaseModel):
    id: str
    created_at: datetime
    thumbnail_url: str
    uploader_name: str


class PhotoAdmin(BaseModel):
    id: str
    created_at: datetime
    original_filename: str | None
    mime_type: str
    size: int
    width: int
    height: int
    uploader_name: str
    caption: str
    status: str
    favorite: bool
    thumbnail_url: str
    original_url: str


class PhotoUploadResponse(BaseModel):
    duplicates_skipped: int = 0
    uploaded: list[PhotoPublic]


class PhotoUpdateAdmin(BaseModel):
    favorite: bool | None = None
    status: str | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None) -> str | None:
        if value is None:
            return value
        allowed = {"uploaded", "approved", "hidden"}
        if value not in allowed:
            raise ValueError("Durum uploaded, approved veya hidden olmalıdır.")
        return value


class AdminLoginRequest(BaseModel):
    email: str
    password: str


class AdminRegisterRequest(BaseModel):
    email: str
    password: str = Field(min_length=8)
    display_name: str | None = Field(default=None, max_length=255)
    # The sign-up form's required "I accept the terms of use" box.
    accept_terms: bool = False


class AdminLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    # Seconds until the token expires; the panel can warn and call /api/admin/refresh before then.
    expires_in: int | None = None
    email: str
    display_name: str | None = None


class AdminChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=8)
    new_password: str = Field(min_length=8)


class AdminDeleteAccountRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class EmailRequest(BaseModel):
    email: str


class AccountTokenConfirm(BaseModel):
    token: str = Field(min_length=20)


class PasswordResetConfirm(AccountTokenConfirm):
    new_password: str = Field(min_length=8)


class SignedPhotoResponse(BaseModel):
    url: str
    expires_in: int
