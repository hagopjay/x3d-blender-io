# Blenderizer Studio as one container: Blender 5.3 (the official Python wheel), the web page, and the team.
FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
      libx11-6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libxext6 libxkbcommon0 libsm6 libice6 libgl1 libegl1 libgomp1 \
 && rm -rf /var/lib/apt/lists/* && useradd -m -u 1000 user
USER user
ENV PATH=/home/user/.local/bin:$PATH PYTHONUNBUFFERED=1 STUDIO_HOST=0.0.0.0 STUDIO_PORT=7860 STUDIO_FOLDER=/home/user/runs
WORKDIR /home/user/app
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir --user -r requirements.txt && python -c "import bpy; print(bpy.app.version_string)"
COPY --chown=user . .
EXPOSE 7860
CMD ["python", "-m", "studio.hub", "--play", "galaxy"]
