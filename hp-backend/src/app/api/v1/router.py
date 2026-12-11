from fastapi import APIRouter

from app.api.v1.account_config import router as account_config_router
from app.api.v1.account_data import router as account_data_router
from app.api.v1.accounts import router as accounts_router
from app.api.v1.admin_users import router as admin_users_router
from app.api.v1.analytics import router as analytics_router
from app.api.v1.auth import router as auth_router
from app.api.v1.events import router as events_router
from app.api.v1.export import router as export_router
from app.api.v1.feature_mapping import router as feature_mapping_router
from app.api.v1.my_activity import router as my_activity_router
from app.api.v1.portfolio_chat import router as portfolio_chat_router
from app.api.v1.regeneration import router as regeneration_router
from app.api.v1.rules import router as rules_router
from app.api.v1.users import router as users_router
from app.api.v1.widgets import router as widgets_router

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth_router)
api_v1_router.include_router(users_router)
api_v1_router.include_router(accounts_router)
api_v1_router.include_router(account_data_router)
api_v1_router.include_router(account_config_router)
api_v1_router.include_router(feature_mapping_router)
api_v1_router.include_router(widgets_router)
api_v1_router.include_router(regeneration_router)
api_v1_router.include_router(admin_users_router)
api_v1_router.include_router(events_router)
api_v1_router.include_router(analytics_router)
api_v1_router.include_router(rules_router)
api_v1_router.include_router(my_activity_router)
api_v1_router.include_router(portfolio_chat_router)
api_v1_router.include_router(export_router)
