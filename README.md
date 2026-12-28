# SABIX Backend

Backend Django REST para SABIX.

## Variables de entorno

Copia `.env.example` a `.env` y configura al menos:

- `DJANGO_SECRET_KEY`: clave aleatoria larga.
- `DJANGO_ALLOWED_HOSTS`: dominios o hostname AWS separados por comas.
- `DATABASE_URL`: URL PostgreSQL de Amazon RDS.
- `DATABASE_SSLMODE`: normalmente `require`.
- `REDIS_URL`: URL de ElastiCache/Redis.
- `DJANGO_TRUST_PROXY_SSL=True` si AWS termina TLS delante de Django.
- `CORS_ALLOWED_ORIGINS`: orígenes permitidos separados por comas.
- Variables de Stripe y correo SMTP segun su uso.

No publiques `.env` ni credenciales en el repositorio o en la imagen.

## Ejecutar localmente

```powershell
Copy-Item .env.example .env
docker compose up --build
```

La API quedara disponible en `http://localhost:8000/health/`.

## Preparar para AWS Elastic Beanstalk

1. Crea una base PostgreSQL en Amazon RDS.
2. Crea Redis en ElastiCache si Django lo usara con cache compartido.
3. Crea el entorno Elastic Beanstalk con el tipo de plataforma Docker.
4. Configura las variables de entorno anteriores desde Configuration > Software.
5. Empaqueta el proyecto incluyendo el `Dockerfile`, sin `.env`, ni `db.sqlite3`.
6. Sube el ZIP o usa una imagen del contenedor mediante tu pipeline.
7. Configura el health check de la aplicacion en `/health/`.
8. Habilita HTTPS en el Load Balancer y configura `DJANGO_TRUST_PROXY_SSL=True`.

El contenedor ejecuta migraciones y `collectstatic` al iniciar.

## Crear el artefacto ZIP

```powershell
$exclude = @(".env",".venv","venv","__pycache__",".pytest_cache","db.sqlite3","staticfiles",".git")
Compress-Archive -Path * -DestinationPath ..\sabix-backend.zip -Force
```
