import re

with open('test_s1_01_models.py', 'r') as f:
    content = f.read()

content = content.replace("async def test_email_unique_across_tenants():\n    async with", "def test_email_unique_across_tenants():\n    async def scenario():\n        async with")
content = content.replace("await session.commit()\n\nasync def test_non", "await session.commit()\n    asyncio.run(scenario())\n\nasync def test_non")

content = content.replace("async def test_non_super_admin_requires_tenant_id():\n    async with", "def test_non_super_admin_requires_tenant_id():\n    async def scenario():\n        async with")
content = content.replace("await session.commit()\n\nasync def test_manager", "await session.commit()\n    asyncio.run(scenario())\n\nasync def test_manager")

content = content.replace("async def test_manager_id_reference():\n    async with", "def test_manager_id_reference():\n    async def scenario():\n        async with")
content = content.replace("assert result.manager_id == m.id\n\ndef test_alembic", "assert result.manager_id == m.id\n    asyncio.run(scenario())\n\ndef test_alembic")

with open('test_s1_01_models.py', 'w') as f:
    f.write(content)
