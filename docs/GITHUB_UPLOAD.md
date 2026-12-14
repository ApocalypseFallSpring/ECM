```bash
cd ecm-repro-anon
rg -n 'sk-[A-Za-z0-9]{10,}|BEGIN (RSA |OPENSSH )?PRIVATE' || echo clean
git init -b main && git add -A && git status
git commit -m "Open-source ECM main method + runtime (anonymized)"
git remote add origin https://github.com/<YOU>/ecm-repro.git
git push -u origin main
```
