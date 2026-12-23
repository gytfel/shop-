from shop.handlers.admin import router as admin_router
from shop.handlers.common import router as common_router
from shop.handlers.user import router as user_router

__all__ = ["common_router", "admin_router", "user_router"]
