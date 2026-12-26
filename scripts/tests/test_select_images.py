"""Which images a run of image-build.yml builds."""
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / 'scripts/select_images.py'
TARGETS = [image['target'] for image in json.loads((REPO / 'packages/kalinka-image/images.json').read_text())]


def select(**inputs):
    return subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(inputs), capture_output=True, text=True)


def picked(result):
    return [image['target'] for image in json.loads(result.stdout)]


class SelectImagesTests(unittest.TestCase):
    def test_a_manual_run_builds_what_is_ticked(self):
        result = select(candidate=True, rpi234=False, rpi5=True, amd64=True, kalinka_version='')
        self.assertEqual(picked(result), ['rpi5', 'amd64'])

    def test_a_display_image_is_picked_apart_from_its_base(self):
        self.assertEqual(picked(select(**{'rpi5': False, 'rpi5-display': True})), ['rpi5-display'])

    def test_a_release_builds_every_image(self):
        self.assertEqual(picked(select(all_images=True, kalinka_version='')), TARGETS)

    def test_the_matrix_is_one_line_with_the_runner_of_each_image(self):
        result = select(rpi5=True)
        self.assertEqual(result.stdout.count('\n'), 1)
        self.assertEqual(json.loads(result.stdout),
                         [{'target': 'rpi5', 'arch': 'arm64', 'runner': 'ubuntu-24.04-arm'}])

    def test_nothing_ticked_fails_rather_than_building_nothing(self):
        result = select(candidate=True, rpi5=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('No image is ticked', result.stderr)

    def test_the_workflow_has_a_box_for_every_image(self):
        workflow = (REPO / '.github/workflows/image-build.yml').read_text()
        manual = workflow[workflow.index('workflow_dispatch:'):workflow.index('workflow_call:')]
        boxes = re.findall(r"^      ([\w-]+):\n        description: .*\n        type: boolean$", manual, re.M)
        self.assertCountEqual(boxes, ['candidate', *TARGETS])


if __name__ == '__main__':
    unittest.main()
