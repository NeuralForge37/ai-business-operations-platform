"""Dependency container holding application-scoped singletons."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.client_ip import IPNetwork
from app.core.config import Settings
from app.core.login_throttle import LoginThrottlePolicy
from app.core.rate_limit import RateLimitStore
from app.core.security import Argon2PasswordService, JWTService
from app.core.storage import DocumentStorage
from app.services.ai_analysis_service import AIAnalysisService
from app.services.ai_job_queue import AIJobQueueService
from app.services.ai_result_publisher import AIResultPublisherService
from app.services.approval_service import ApprovalService
from app.services.auth_service import AuthService
from app.services.document_service import DocumentService
from app.services.evaluation_service import EvaluationService
from app.services.hr_profile_service import HRProfileService
from app.services.leave_policy_service import LeavePolicyService
from app.services.leave_workflow_service import LeaveWorkflowService
from app.services.notification_service import NotificationService
from app.services.policy_service import PolicyService
from app.services.reference_service import ReferenceService
from app.services.request_service import RequestService
from app.services.task_workflow_service import TaskWorkflowService
from app.services.user_service import UserService


@dataclass
class AppContainer:
    """Typed application container stored on FastAPI app.state."""

    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    trusted_proxies: tuple[IPNetwork, ...]
    rate_limiter: RateLimitStore
    password_service: Argon2PasswordService
    jwt_service: JWTService
    throttle_policy: LoginThrottlePolicy
    auth_service: AuthService
    user_service: UserService
    storage: DocumentStorage
    reference_service: ReferenceService
    policy_service: PolicyService
    request_service: RequestService
    document_service: DocumentService
    evaluation_service: EvaluationService
    notification_service: NotificationService
    task_workflow_service: TaskWorkflowService
    approval_service: ApprovalService
    ai_job_queue_service: AIJobQueueService
    ai_result_publisher_service: AIResultPublisherService
    ai_analysis_service: AIAnalysisService
    hr_profile_service: HRProfileService
    leave_policy_service: LeavePolicyService
    leave_workflow_service: LeaveWorkflowService
