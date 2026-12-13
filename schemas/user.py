from pydantic import BaseModel, EmailStr, Field
from typing import Optional
from .common import BaseRequest, BaseResponse, AuthResponse

# ------------------------------- User Management Models ------------------------------- #

#                          ------- Incoming -------                           #

class UserCreateReq(BaseRequest):
    email: EmailStr
    password: str = Field(min_length=8, description="Password must be at least 8 characters")

#                          ------- Outgoing -------                           #

class UserCreateResp(BaseResponse):
    """User creation response with authentication data"""
    data: Optional[AuthResponse] = None
