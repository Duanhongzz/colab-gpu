"""doctor --setup against mock_colab.py: each broken SETUP.md step is named, and no credential is ever printed.

    python3 -m unittest discover -s tests -v
"""
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_colab_gpu import DRIVER, DriverTest  # noqa: E402

SECRETS = ('1-id.apps.googleusercontent.com', 'GOCSPX-secret', 'good-refresh', 'demo-project', 'mock-access')


class Setup(DriverTest):
    def setUp(self):
        super().setUp()
        self.env.update(COLAB_GPU_DRIVE=self.base, COLAB_REFRESH_TOKEN='1//good-refresh')

    def setup_check(self, expect_code):
        p = subprocess.run([sys.executable, str(DRIVER), 'doctor', '--setup'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, expect_code, out)
        for name in ('COLAB_CLIENT_ID', 'COLAB_CLIENT_SECRET', 'COLAB_REFRESH_TOKEN', 'COLAB_QUOTA_PROJECT'):
            value = self.env.get(name, '').strip()
            if len(value) > 3:
                self.assertNotIn(value, out, f'{name} was printed')
        for value in SECRETS:
            self.assertNotIn(value, out)
        self.assertEqual(self.state.runtimes, {}, 'doctor --setup must not create runtimes')
        return out

    def assert_stuck(self, step, *words):
        out = self.setup_check(1)
        self.assertIn(f'卡在 SETUP.md {step}', out)
        for w in words:
            self.assertIn(w, out)
        return out

    def test_everything_done(self):
        out = self.setup_check(0)
        self.assertIn('一次性设置都做好了', out)
        self.assertIn('SUBSCRIPTION_TIER_PRO', out)
        self.assertIn('L4', out)
        self.assertNotIn('✗', out)

    def test_missing_variable_points_to_step_7(self):
        del self.env['COLAB_REFRESH_TOKEN']
        self.assert_stuck('第 7 步', 'COLAB_REFRESH_TOKEN：没设置')

    def test_missing_quota_project_is_only_a_warning(self):
        del self.env['COLAB_QUOTA_PROJECT']
        out = self.setup_check(0)
        self.assertIn('COLAB_QUOTA_PROJECT：没设置', out)

    def test_all_variables_are_checked_even_after_a_bad_one(self):
        self.env['COLAB_CLIENT_ID'] = 'zz-not-an-id-zz'
        del self.env['COLAB_CLIENT_SECRET']
        out = self.assert_stuck('第 5 步', '不像客户端 ID')
        self.assertIn('COLAB_CLIENT_SECRET：没设置', out)
        self.assertIn('✓ COLAB_REFRESH_TOKEN', out)

    def test_bad_secret_format(self):
        self.env['COLAB_CLIENT_SECRET'] = 'zz-secret-zz'
        self.assert_stuck('第 5 步', '不像客户端密钥')

    def test_pasting_slips_are_fixed_and_named(self):
        self.env['COLAB_CLIENT_SECRET'] = ' GOCSPX-secret&scope=&grant_type=authorization_code\n'
        out = self.setup_check(0)
        self.assertIn('截掉了 & 之后', out)

    def test_access_token_instead_of_refresh_token(self):
        self.env['COLAB_REFRESH_TOKEN'] = 'ya29.zz-access-zz'
        self.assert_stuck('第 6 步', '访问令牌')

    def test_authorization_code_instead_of_refresh_token(self):
        self.env['COLAB_REFRESH_TOKEN'] = '4/zz-code-zz'
        self.assert_stuck('第 6 步', '授权码', 'Exchange authorization code')

    def test_project_name_instead_of_id(self):
        self.env['COLAB_QUOTA_PROJECT'] = 'My Colab Project'
        self.assert_stuck('第 1 步', '不像 Project ID')

    def test_project_number_is_accepted(self):
        self.env['COLAB_QUOTA_PROJECT'] = '123456789012'
        self.assertIn('项目编号', self.setup_check(0))

    def test_unknown_client(self):
        self.env['COLAB_CLIENT_ID'] = '2-other.apps.googleusercontent.com'
        self.assert_stuck('第 5 步', 'invalid_client')

    def test_token_from_playground_own_client(self):
        self.env['COLAB_REFRESH_TOKEN'] = '1//playground-refresh'
        self.assert_stuck('第 6 步', 'unauthorized_client', 'Use your own OAuth credentials')

    def test_expired_refresh_token(self):
        self.env['COLAB_REFRESH_TOKEN'] = '1//zz-expired-zz'
        self.assert_stuck('第 4 步', 'invalid_grant', '正式版')

    def test_token_without_colab_scope(self):
        self.state.scope = 'https://www.googleapis.com/auth/drive.file'
        self.assert_stuck('第 6 步', 'colaboratory')

    def test_colab_api_not_enabled(self):
        self.state.colab_disabled = True
        self.assert_stuck('第 2 步', 'SERVICE_DISABLED')

    def test_quota_project_not_usable(self):
        self.state.quota_projects = {'someone-elses-project'}
        self.assert_stuck('第 1 步', 'USER_PROJECT_DENIED')

    def test_free_tier_without_gpus(self):
        self.state.tier = 'SUBSCRIPTION_TIER_FREE'
        self.state.specs = [s for s in self.state.specs if s['key']['variant'] == 'VARIANT_CPU']
        self.assert_stuck('「开始前」', 'SUBSCRIPTION_TIER_FREE', 'Before you start')

    def test_free_tier_with_gpus_is_a_warning(self):
        self.state.tier = 'SUBSCRIPTION_TIER_FREE'
        out = self.setup_check(0)
        self.assertIn('没有付费档', out)

    def test_drive_api_off_is_only_a_warning(self):
        self.state.drive_disabled = True
        out = self.setup_check(0)
        self.assertIn('不开也能跑', out)
        self.assertIn('第 2 步也启用 Google Drive API', out)

    def test_token_without_drive_scope_is_only_a_warning(self):
        self.state.scope = 'https://www.googleapis.com/auth/colaboratory'
        out = self.setup_check(0)
        self.assertIn('没有 drive.file', out)
        self.assertIn('第 6 步', out)
        self.assertEqual(self.state.drive_media, [])


if __name__ == '__main__':
    unittest.main()
