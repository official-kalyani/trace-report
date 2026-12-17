import os
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-this-secret")
DEBUG = os.getenv("DEBUG", "True").lower() == "true"
ALLOWED_HOSTS = [x.strip() for x in os.getenv("ALLOWED_HOSTS","127.0.0.1,localhost").split(",") if x.strip()]
RENDER_EXTERNAL_HOSTNAME = os.getenv("RENDER_EXTERNAL_HOSTNAME")
if RENDER_EXTERNAL_HOSTNAME:
 ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
 CSRF_TRUSTED_ORIGINS = [f"https://{RENDER_EXTERNAL_HOSTNAME}"]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
INSTALLED_APPS = [
 "django.contrib.admin","django.contrib.auth","django.contrib.contenttypes",
 "django.contrib.sessions","django.contrib.messages","django.contrib.staticfiles","core",
 "rest_framework",
]
MIDDLEWARE = [
 "django.middleware.security.SecurityMiddleware",'whitenoise.middleware.WhiteNoiseMiddleware',"django.contrib.sessions.middleware.SessionMiddleware",
 "django.middleware.common.CommonMiddleware","django.middleware.csrf.CsrfViewMiddleware",
 "django.contrib.auth.middleware.AuthenticationMiddleware","django.contrib.messages.middleware.MessageMiddleware",
 "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
SESSION_COOKIE_AGE = 60 * 60
SESSION_SAVE_EVERY_REQUEST = True
ROOT_URLCONF="cyber_exper.urls"
TEMPLATES=[{"BACKEND":"django.template.backends.django.DjangoTemplates","DIRS":[BASE_DIR/"templates"],
 "APP_DIRS":True,"OPTIONS":{"context_processors":["django.template.context_processors.debug",
 "django.template.context_processors.request","django.contrib.auth.context_processors.auth",
 "django.contrib.messages.context_processors.messages",
 "core.context_processors.unread_notification_count"]}}]
WSGI_APPLICATION="cyber_exper.wsgi.application"
DATABASE_URL = os.getenv("DATABASE_URL")
if DATABASE_URL:
 import dj_database_url
 DATABASES={"default":dj_database_url.parse(
  DATABASE_URL,
  conn_max_age=600,
  ssl_require=not DEBUG,
 )}
else:
 DATABASES={"default":{"ENGINE":"django.db.backends.sqlite3",
  "NAME":BASE_DIR / os.getenv("SQLITE_NAME","db.sqlite3")}}
EMAIL_BACKEND=os.getenv("EMAIL_BACKEND","django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST=os.getenv("EMAIL_HOST","")
EMAIL_PORT=int(os.getenv("EMAIL_PORT","587"))
EMAIL_USE_TLS=os.getenv("EMAIL_USE_TLS","True").lower()=="true"
EMAIL_HOST_USER=os.getenv("EMAIL_HOST_USER","")
EMAIL_HOST_PASSWORD=os.getenv("EMAIL_HOST_PASSWORD","")
DEFAULT_FROM_EMAIL=os.getenv("DEFAULT_FROM_EMAIL",EMAIL_HOST_USER)
EMAIL_TIMEOUT=int(os.getenv("EMAIL_TIMEOUT","10"))
AUTH_PASSWORD_VALIDATORS=[{"NAME":"django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
 {"NAME":"django.contrib.auth.password_validation.MinimumLengthValidator"},
 {"NAME":"django.contrib.auth.password_validation.CommonPasswordValidator"}]
REST_FRAMEWORK={
 "DEFAULT_AUTHENTICATION_CLASSES":(
  "rest_framework_simplejwt.authentication.JWTAuthentication",
 ),
 "DEFAULT_PERMISSION_CLASSES":(
  "rest_framework.permissions.IsAuthenticated",
 ),
 "DEFAULT_PAGINATION_CLASS":"rest_framework.pagination.PageNumberPagination",
 "PAGE_SIZE":20,
}
SIMPLE_JWT={
 "ACCESS_TOKEN_LIFETIME":timedelta(minutes=15),
 "REFRESH_TOKEN_LIFETIME":timedelta(days=1),
}
LANGUAGE_CODE="en-in"
TIME_ZONE="Asia/Kolkata"
USE_I18N=True
USE_TZ=True
STATIC_URL="/static/"
STATICFILES_DIRS=[BASE_DIR/"static"] if (BASE_DIR/"static").exists() else []
STATIC_ROOT=BASE_DIR/"staticfiles"
if not DEBUG:
 STORAGES={
  "default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
  "staticfiles":{"BACKEND":"whitenoise.storage.CompressedManifestStaticFilesStorage"},
 }
MEDIA_URL="/media/"
MEDIA_ROOT=BASE_DIR/"media"
DEFAULT_AUTO_FIELD="django.db.models.BigAutoField"
LOGIN_URL="login"
LOGIN_REDIRECT_URL="dashboard"
LOGOUT_REDIRECT_URL="login"
