FROM node:22-alpine AS frontend

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY tailwind.config.js postcss.config.js ./
COPY assets/static/src ./assets/static/src
COPY templates ./templates
COPY accounts ./accounts
COPY projects ./projects
COPY viewer ./viewer
COPY renders ./renders
COPY bluemap_configs ./bluemap_configs
COPY rendering_extensions ./rendering_extensions
RUN npm run build:css


FROM eclipse-temurin:25-jre AS java_runtime


FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV JAVA_HOME=/opt/java/openjdk
ENV PATH="${JAVA_HOME}/bin:${PATH}"

WORKDIR /app

COPY --from=java_runtime /opt/java/openjdk /opt/java/openjdk

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=frontend /app/assets/static/css/app.css /app/assets/static/css/app.css
COPY --from=frontend /app/node_modules/lucide-static/icons /app/node_modules/lucide-static/icons

RUN mkdir -p /app/data/source-worlds /app/data/resource-sources /app/data/extensions /app/data/bluemap/config /app/data/bluemap/web /app/data/tmp /app/bin
RUN python manage.py collectstatic --noinput

EXPOSE 8000

CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]
