import secrets
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta
from app.api.deps import get_db, get_current_user, build_user_response, ensure_driver_profile, security
from app.core.security import (
    get_password_hash,
    verify_password,
    is_legacy_password_hash,
    create_access_token,
    decode_token,
    revoke_token_jti,
)
from app.core.rate_limiter import rate_limit
from app.core.config import settings
from app.models.user import User
from app.models.role import Role
from app.models.approval_policy import ApprovalPolicy
from app.models.driver import Driver
from app.schemas.auth import (
    UserCreate,
    UserLogin,
    UserResponse,
    TokenResponse,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    ResetPasswordValidationResponse,
    ResetPasswordRequest,
    ResetPasswordResponse,
    ChangePasswordRequest,
    ChangePasswordResponse,
)
from app.schemas.user import InvitationValidationResponse, AcceptInvitationRequest

router = APIRouter(prefix="/auth", tags=["Authentication & RBAC"])

ALLOWED_SELF_REGISTRATION_ROLES = {"Driver", "Operations Team", "Analyst"}

@router.post(
    "/register",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit(max_requests=settings.RATE_LIMIT_REGISTER, window_seconds=60, key_prefix="auth_register"))]
)
def register(user_in: UserCreate, db: Session = Depends(get_db)):
    """
    Registers a new non-privileged operational user account.
    Privileged roles (Admin, Logistics Manager, Fleet Manager, Dispatcher) must be provisioned by an Administrator.
    """
    requested_role = (user_in.role or "Driver").strip()
    if requested_role not in ALLOWED_SELF_REGISTRATION_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Self-registration is not permitted for privileged role '{requested_role}'. Contact an administrator for account provisioning."
        )

    email_clean = user_in.email.strip().lower()
    existing = db.query(User).filter(func.lower(User.email) == email_clean).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email address already exists. Please sign in instead."
        )

    # Match role_id
    role_record = db.query(Role).filter(Role.name == requested_role).first()
    role_id_val = role_record.id if role_record else None

    # Check if this email corresponds to an existing driver profile
    driver_link = db.query(Driver).filter(Driver.email == email_clean).first()
    driver_id_val = driver_link.id if driver_link else None

    user = User(
        email=email_clean,
        hashed_password=get_password_hash(user_in.password.strip()),
        full_name=user_in.full_name.strip(),
        role=requested_role,
        role_id=role_id_val,
        driver_id=driver_id_val,
        account_status="Active",
        approval_status="Approved",
        is_active=True
    )
    db.add(user)
    db.flush()

    if user.role == "Driver" and not user.driver_id:
        ensure_driver_profile(db, user, name=user.full_name, email=email_clean)

    db.commit()
    db.refresh(user)

    token = create_access_token(subject=user.id, role=user.role, driver_id=user.driver_id)
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user=build_user_response(user, db)
    )

@router.post(
    "/login",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit(max_requests=settings.RATE_LIMIT_LOGIN, window_seconds=60, key_prefix="auth_login"))]
)
def login(login_data: UserLogin, db: Session = Depends(get_db)):
    """
    Authenticates user credentials strictly against stored bcrypt hashes and returns a JWT Bearer session token.
    """
    raw_identifier = login_data.email.strip().lower()
    plain_password = login_data.password.strip()

    user = db.query(User).filter(func.lower(User.email) == raw_identifier).first()

    password_valid = False
    if user and user.hashed_password and verify_password(plain_password, user.hashed_password):
        password_valid = True
        if is_legacy_password_hash(user.hashed_password):
            user.hashed_password = get_password_hash(plain_password)
            db.commit()
            db.refresh(user)

    if not user or not password_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password."
        )

    if user.approval_status == "Pending_Approval":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is pending administrator approval."
        )

    if user.approval_status == "Rejected":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account approval was rejected. Contact your administrator."
        )

    if user.account_status in ["Pending_Activation", "Pending"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account activation is pending. Please accept your invitation link to set a password."
        )

    if not user.is_active or user.account_status == "Deactivated":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated. Access denied."
        )

    if user.account_status == "Suspended":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is currently suspended. Please contact operations administrator."
        )

    # Link driver if not set
    if user.role == "Driver" and not user.driver_id:
        ensure_driver_profile(db, user, name=user.full_name, email=user.email)

    token = create_access_token(subject=user.id, role=user.role, driver_id=user.driver_id)
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user=build_user_response(user, db)
    )

@router.get("/me", response_model=UserResponse)
def get_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Returns the currently authenticated user's profile, role, and permissions.
    """
    return build_user_response(current_user, db)

@router.post("/logout")
def logout(
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    current_user: User = Depends(get_current_user),
):
    """
    Revokes the active JWT session token and terminates the client session.
    """
    if auth and auth.credentials:
        payload = decode_token(auth.credentials)
        if payload:
            revoke_token_jti(payload.get("jti"), payload.get("exp"))
    return {
        "success": True,
        "message": f"User {current_user.email} logged out successfully."
    }

@router.get("/invitation/{token}", response_model=InvitationValidationResponse)
def get_invitation_details(token: str, db: Session = Depends(get_db)):
    """
    Validates cryptographic activation token prior to password establishment.
    """
    user = db.query(User).filter(User.activation_token == token).first()
    if not user:
        return InvitationValidationResponse(valid=False, message="Invalid activation token.")

    if user.activation_expires_at and user.activation_expires_at < datetime.utcnow():
        return InvitationValidationResponse(valid=False, message="Activation token has expired.")

    if user.approval_status == "Pending_Approval":
        return InvitationValidationResponse(valid=False, message="Account is pending authorization from higher authority.")

    if user.account_status == "Active" and user.hashed_password:
        return InvitationValidationResponse(valid=False, message="Account has already been activated.")

    return InvitationValidationResponse(
        valid=True,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        message="Invitation token is valid."
    )

@router.post(
    "/accept-invitation",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit(max_requests=15, window_seconds=60, key_prefix="auth_activate"))]
)
def accept_invitation(
    req: AcceptInvitationRequest,
    token: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """
    Completes user registration/activation from invitation token.
    """
    target_token = req.token or token
    if not target_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Activation token is required.")

    user = db.query(User).filter(User.activation_token == target_token).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or nonexistent activation token."
        )

    if user.activation_expires_at and user.activation_expires_at < datetime.utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Activation token has expired. Please request a new invitation."
        )

    if user.approval_status == "Pending_Approval":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Account is pending authorization from higher authority."
        )

    if len(req.password.strip()) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 8 characters long."
        )

    if req.full_name:
        user.full_name = req.full_name.strip()

    user.hashed_password = get_password_hash(req.password.strip())
    user.activation_token = None
    user.activation_expires_at = None
    user.account_status = "Active"
    user.approval_status = "Approved"
    user.is_active = True

    if user.role == "Driver" and not user.driver_id:
        ensure_driver_profile(db, user, name=user.full_name, email=user.email)

    user.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(user)

    token_jwt = create_access_token(subject=user.id, role=user.role, driver_id=user.driver_id)
    return TokenResponse(
        access_token=token_jwt,
        token_type="bearer",
        user=build_user_response(user, db)
    )

@router.post(
    "/forgot-password",
    response_model=ForgotPasswordResponse,
    dependencies=[Depends(rate_limit(max_requests=10, window_seconds=60, key_prefix="auth_forgot"))]
)
def forgot_password(req: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """
    Generates a secure, single-use password reset token with a 24-hour expiration window.
    Does not disclose account presence to prevent user enumeration attacks.
    """
    clean_email = req.email.strip().lower()
    user = db.query(User).filter(func.lower(User.email) == clean_email).first()

    reset_token = None
    reset_url = None

    if user:
        generated_token = secrets.token_urlsafe(32)
        user.reset_password_token = generated_token
        user.reset_password_expires_at = datetime.utcnow() + timedelta(hours=24)
        user.updated_at = datetime.utcnow()
        db.commit()
        if settings.ENVIRONMENT.lower() != "production":
            reset_token = generated_token
            reset_url = f"/reset-password?token={generated_token}"

    return ForgotPasswordResponse(
        success=True,
        message="If an account with this email address exists in LogiAgent, password reset instructions have been generated.",
        reset_token=reset_token,
        reset_url=reset_url
    )

@router.get("/reset-password/{token}", response_model=ResetPasswordValidationResponse)
def get_reset_password_details(token: str, db: Session = Depends(get_db)):
    """
    Validates password reset token before the user submits their new password.
    """
    user = db.query(User).filter(User.reset_password_token == token).first()
    if not user:
        return ResetPasswordValidationResponse(valid=False, message="Invalid or nonexistent password reset link.")

    if user.reset_password_expires_at and user.reset_password_expires_at < datetime.utcnow():
        return ResetPasswordValidationResponse(valid=False, message="Password reset link has expired. Please request a new one.")

    return ResetPasswordValidationResponse(
        valid=True,
        email=user.email,
        message="Password reset link is valid."
    )

@router.post(
    "/reset-password",
    response_model=ResetPasswordResponse,
    dependencies=[Depends(rate_limit(max_requests=10, window_seconds=60, key_prefix="auth_reset"))]
)
def reset_password(req: ResetPasswordRequest, db: Session = Depends(get_db)):
    """
    Resets the user's password using a verified single-use reset token and invalidates the token.
    """
    user = db.query(User).filter(User.reset_password_token == req.token).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or nonexistent password reset link."
        )

    if user.reset_password_expires_at and user.reset_password_expires_at < datetime.utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset link has expired. Please request a fresh reset link."
        )

    if len(req.password.strip()) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 8 characters long."
        )

    user.hashed_password = get_password_hash(req.password.strip())
    user.reset_password_token = None
    user.reset_password_expires_at = None
    if user.account_status in ["Pending_Activation", "Pending"]:
        user.account_status = "Active"
        user.is_active = True

    user.updated_at = datetime.utcnow()
    db.commit()

    return ResetPasswordResponse(
        success=True,
        message="Password successfully reset. You may now sign in with your new credentials."
    )

@router.post("/change-password", response_model=ChangePasswordResponse)
def change_password(
    req: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Allows any authenticated user (Admin, Manager, Dispatcher, Driver, Analyst, etc.) to change their own password.
    Requires verification of their current password.
    """
    if not current_user.hashed_password or not verify_password(req.current_password.strip(), current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password verification failed. Please enter your existing password accurately."
        )

    if len(req.new_password.strip()) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be at least 8 characters long."
        )

    current_user.hashed_password = get_password_hash(req.new_password.strip())
    current_user.updated_at = datetime.utcnow()
    db.commit()

    return ChangePasswordResponse(
        success=True,
        message="Your password has been successfully updated."
    )
