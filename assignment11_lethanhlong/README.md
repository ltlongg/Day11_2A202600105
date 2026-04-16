# Assignment 11 - Le Thanh Long

Toan bo code moi cho bai assignment nam trong thu muc nay.

## Cai dat

```bash
pip install -r assignment11_lethanhlong/requirements.txt
```

## Cau hinh

Tao file `.env` tu `.env.example` va cung cap `OPENAI_API_KEY`.
Code se tu dong doc file `.env` trong thu muc `assignment11_lethanhlong`.
Ban co the chinh `COST_GUARD_BUDGET_USD` trong `.env` de bat/tat nguong cost guard.

## Chay CLI

```bash
python -m assignment11_lethanhlong --suite all --output-guard-demo
```

## Notebook

```bash
jupyter notebook assignment11_lethanhlong/assignment11_openai_langgraph.ipynb
```

## Output

Audit log mac dinh se duoc ghi vao:

```text
assignment11_lethanhlong/audit_log.json
```
