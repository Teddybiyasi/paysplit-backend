import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

WalletCategory = Literal["savings", "emergency", "rent", "bills", "education", "travel", "investment", "other"]
BeneficiaryCategory = Literal["family", "personal", "rent", "utilities", "education", "bills", "other"]


class SignupIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    confirm_password: str


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class RefreshIn(BaseModel):
    refresh_token: str


class TokenIn(BaseModel):
    token: str


class EmailIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


class ProfileUpdateIn(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    country: str | None = Field(default=None, min_length=2, max_length=2)
    expected_salary_day: int | None = Field(default=None, ge=1, le=31)
    notify_email: bool | None = None
    notify_in_app: bool | None = None

    @field_validator("country")
    @classmethod
    def upper_country(cls, v):
        return v.upper() if v else v

    @field_validator("phone")
    @classmethod
    def check_phone(cls, v):
        if v is None:
            return v
        digits = v.replace(" ", "").replace("-", "")
        if not (digits.startswith("+") and digits[1:].isdigit() and 8 <= len(digits) <= 16) and not (
                digits.isdigit() and 7 <= len(digits) <= 15):
            raise ValueError("Invalid phone number")
        return digits


class KycStartIn(BaseModel):
    id_type: Literal["bvn", "nin", "passport", "national_id"]
    id_number: str = Field(min_length=4, max_length=32)
    date_of_birth: date | None = None


class LivenessIn(BaseModel):
    image_base64: str = Field(min_length=4)


class ExpectedDateIn(BaseModel):
    expected_salary_day: int = Field(ge=1, le=31)


class WalletIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    category: WalletCategory
    target_amount_kobo: int | None = Field(default=None, gt=0)
    description: str | None = Field(default=None, max_length=1000)


class WalletUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    category: WalletCategory | None = None
    target_amount_kobo: int | None = Field(default=None, gt=0)
    clear_target: bool = False
    description: str | None = Field(default=None, max_length=1000)


class WalletTransferIn(BaseModel):
    amount_kobo: int = Field(gt=0)


class BeneficiaryIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    category: BeneficiaryCategory
    bank_name: str = Field(min_length=1, max_length=160)
    bank_code: str = Field(min_length=2, max_length=16)
    account_number: str = Field(pattern=r"^\d{10}$")
    narration: str | None = Field(default=None, max_length=100)


class BeneficiaryUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    category: BeneficiaryCategory | None = None
    bank_name: str | None = Field(default=None, min_length=1, max_length=160)
    bank_code: str | None = Field(default=None, min_length=2, max_length=16)
    account_number: str | None = Field(default=None, pattern=r"^\d{10}$")
    narration: str | None = Field(default=None, max_length=100)


class AccountLookupIn(BaseModel):
    bank_code: str
    account_number: str = Field(pattern=r"^\d{10}$")


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    destination_type: Literal["wallet", "beneficiary"]
    destination_id: uuid.UUID
    allocation_type: Literal["fixed", "percentage"]
    amount_kobo: int | None = Field(default=None, gt=0)
    percentage: Decimal | None = Field(default=None, gt=0, le=100, decimal_places=2)
    priority: int = Field(ge=1, le=10)

    @model_validator(mode="after")
    def check_value(self):
        if self.allocation_type == "fixed" and (self.amount_kobo is None or self.percentage is not None):
            raise ValueError("Fixed rules require amount_kobo only")
        if self.allocation_type == "percentage" and (self.percentage is None or self.amount_kobo is not None):
            raise ValueError("Percentage rules require percentage only")
        return self


class RuleUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    allocation_type: Literal["fixed", "percentage"] | None = None
    amount_kobo: int | None = Field(default=None, gt=0)
    percentage: Decimal | None = Field(default=None, gt=0, le=100, decimal_places=2)
    priority: int | None = Field(default=None, ge=1, le=10)
    destination_type: Literal["wallet", "beneficiary"] | None = None
    destination_id: uuid.UUID | None = None


class RunNowIn(BaseModel):
    confirm: bool = True


class AdminPayInIn(BaseModel):
    user_id: uuid.UUID
    amount_kobo: int = Field(gt=0, le=100_000_000_00)


class NotificationPrefsIn(BaseModel):
    notify_email: bool | None = None
    notify_in_app: bool | None = None


_ = datetime
