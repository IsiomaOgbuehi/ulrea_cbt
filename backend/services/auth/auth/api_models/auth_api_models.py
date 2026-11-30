from pydantic import BaseModel
from auth.database.schema import OrganizationCreate, OrganizationRead
from .user_api_models import UserReadResponse, UserSignupCreate, UserRead
from .token import TokenData

class SignUp(BaseModel):
    organization: OrganizationCreate
    user: UserSignupCreate
    accept_terms: bool = False      # must be true: terms of use and privacy notice
    # Must be true: for students under 18 it adds, the organisation has their
    # parents' or guardians' consent to use Juwazi.
    confirm_parental_consent: bool = False

class SignUpResponse(BaseModel):
    organization: OrganizationRead
    user: UserReadResponse
    # token: TokenData
    otp_required: bool = True        # frontend uses this to route to OTP screen
    otp_sent_to: str
    otp: str | None = None # only populated in dev, stripped in prod 