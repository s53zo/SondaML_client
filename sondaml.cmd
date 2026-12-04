@echo off
if defined SONDAML_PYTHON (
  "%SONDAML_PYTHON%" "%~dp0client\app.py" %*
) else (
  py -3 "%~dp0client\app.py" %*
)
exit /b %errorlevel%
