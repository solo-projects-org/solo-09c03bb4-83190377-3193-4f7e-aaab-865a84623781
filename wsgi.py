"""Docker / gunicorn 入口。"""
from app import create_app

application = create_app()
app = application
