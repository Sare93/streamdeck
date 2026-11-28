@echo off
rem Inicia o Stream Deck escondido na bandeja do Windows (sem janela de console).
rem Clique no icone da bandeja para abrir o editor.
cd /d "%~dp0"
start "" pythonw editor.py --minimized
