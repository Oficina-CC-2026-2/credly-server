with open('tests/test_s1_07_rls.py', 'r') as f:
    content = f.read()

content = content.replace(
    "result = await session.execute(text('SELECT * FROM \"user\"'))",
    "res_role = await session.execute(text('SELECT current_user, current_setting(\\'app.current_tenant\\', true)')); print('\\n---> DEBUG STATE:', res_role.fetchall()); result = await session.execute(text('SELECT * FROM \"user\"'))"
)

with open('tests/test_s1_07_rls.py', 'w') as f:
    f.write(content)
