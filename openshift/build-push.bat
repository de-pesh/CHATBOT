@echo off
REM Builds the chatbot-service image and pushes it to Quay.
REM Run from CMD on a machine with Docker that can reach the registry.
REM
REM   docker login quay-quay-registry.apps.dda-desc-az1-01.desccii.local
REM   openshift\build-push.bat v1                   :: build chatbot-service (default)
REM   openshift\build-push.bat v1 frontend          :: build frontend only
REM   openshift\build-push.bat v1 tika              :: mirror tika only
REM   openshift\build-push.bat v1 all               :: build all three
REM
REM Optional env-var overrides (set before running):
REM   REGISTRY          Quay registry prefix  (default: quay-quay-registry.../dda-desc)
REM   API_URL           frontend API address  (default: https://chatbot-api.apps.dda-desc-az1-01.desccii.local)
REM   BASE_REGISTRY     RH base image mirror  (default: registry.access.redhat.com)
REM   PIP_INDEX_URL     internal PyPI mirror  (default: empty)
REM   PIP_TRUSTED_HOST  internal PyPI host    (default: empty)
REM   NPM_REGISTRY      internal npm mirror   (default: empty)
REM   EPEL_RPM_URL      internal EPEL RPM URL (default: Fedora CDN)
REM   NODE_IMAGE        UBI9 Node image       (default: Dockerfile default)
REM   NGINX_IMAGE       UBI9 nginx image      (default: Dockerfile default)
REM   TIKA_SOURCE       Tika source image     (default: apache/tika:4.0.0)

setlocal enabledelayedexpansion

IF "%~1"=="" (
    echo Usage: openshift\build-push.bat ^<image-tag^> [chatbot-service^|frontend^|tika]
    exit /b 1
)
SET TAG=%~1
SET ONLY=%~2
IF "%ONLY%"=="" SET ONLY=chatbot-service

IF "%REGISTRY%"==""      SET REGISTRY=quay-quay-registry.apps.dda-desc-az1-01.desccii.local/dda-desc
IF "%API_URL%"==""       SET API_URL=https://chatbot-api.apps.dda-desc-az1-01.desccii.local
IF "%BASE_REGISTRY%"=="" SET BASE_REGISTRY=registry.access.redhat.com
IF "%EPEL_RPM_URL%"==""  SET EPEL_RPM_URL=https://dl.fedoraproject.org/pub/epel/epel-release-latest-9.noarch.rpm
IF "%TIKA_SOURCE%"==""   SET TIKA_SOURCE=apache/tika:4.0.0

REM Change to repo root (one level above the openshift\ folder)
CD /D "%~dp0\.."

REM ---- chatbot-service (HTTP API + ingest worker share one image) -------------
IF NOT "%ONLY%"=="chatbot-service" IF NOT "%ONLY%"=="all" GOTO skip_chatbot
echo.
echo ==^> %REGISTRY%/chatbot-service:%TAG%
SET BARGS=--build-arg BASE_REGISTRY=%BASE_REGISTRY% --build-arg EPEL_RPM_URL=%EPEL_RPM_URL% --build-arg OCR_MODE=optional
IF NOT "%PIP_INDEX_URL%"==""    SET BARGS=%BARGS% --build-arg PIP_INDEX_URL=%PIP_INDEX_URL%
IF NOT "%PIP_TRUSTED_HOST%"=="" SET BARGS=%BARGS% --build-arg PIP_TRUSTED_HOST=%PIP_TRUSTED_HOST%
docker build --platform linux/amd64 -t %REGISTRY%/chatbot-service:%TAG% %BARGS% chatbot-service
IF ERRORLEVEL 1 ( echo BUILD FAILED: chatbot-service & exit /b 1 )
docker push %REGISTRY%/chatbot-service:%TAG%
IF ERRORLEVEL 1 ( echo PUSH FAILED: chatbot-service & exit /b 1 )
:skip_chatbot

REM ---- frontend ---------------------------------------------------------------
IF NOT "%ONLY%"=="frontend" IF NOT "%ONLY%"=="all" GOTO skip_frontend
echo.
echo ==^> %REGISTRY%/chatbot-frontend:%TAG%
SET BARGS=--build-arg BASE_REGISTRY=%BASE_REGISTRY% --build-arg BUILD_SCRIPT=build:local --build-arg VITE_API_BASE_URL=%API_URL%
IF NOT "%NODE_IMAGE%"==""   SET BARGS=%BARGS% --build-arg NODE_IMAGE=%NODE_IMAGE%
IF NOT "%NGINX_IMAGE%"==""  SET BARGS=%BARGS% --build-arg NGINX_IMAGE=%NGINX_IMAGE%
IF NOT "%NPM_REGISTRY%"=="" SET BARGS=%BARGS% --build-arg NPM_REGISTRY=%NPM_REGISTRY%
docker build --platform linux/amd64 -t %REGISTRY%/chatbot-frontend:%TAG% %BARGS% FE
IF ERRORLEVEL 1 ( echo BUILD FAILED: chatbot-frontend & exit /b 1 )
docker push %REGISTRY%/chatbot-frontend:%TAG%
IF ERRORLEVEL 1 ( echo PUSH FAILED: chatbot-frontend & exit /b 1 )
:skip_frontend

REM ---- tika (mirror into Quay so the cluster needs no internet access) --------
IF NOT "%ONLY%"=="tika" IF NOT "%ONLY%"=="all" GOTO skip_tika
echo.
echo ==^> %REGISTRY%/tika:4.0.0
docker pull --platform linux/amd64 %TIKA_SOURCE%
IF ERRORLEVEL 1 ( echo PULL FAILED: %TIKA_SOURCE% & exit /b 1 )
docker tag %TIKA_SOURCE% %REGISTRY%/tika:4.0.0
docker push %REGISTRY%/tika:4.0.0
IF ERRORLEVEL 1 ( echo PUSH FAILED: tika & exit /b 1 )
:skip_tika

echo.
echo Pushed %ONLY% tag %TAG%.  Next:  oc login ^<api-url^>  then  openshift\deploy.bat %TAG%
endlocal
