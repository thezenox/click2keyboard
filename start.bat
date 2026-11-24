@echo off
rem Zwift Click -> keyboard shifter, command line.
rem Pass extra args through, e.g. start.bat --up up --down down
python "%~dp0zwift_click_keys.py" %*
