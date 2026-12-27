import csv
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from aws_nuke_exporter.exceptions import InvalidExtensionError, ExportToJsonError, ExportToCsvError, ProcessingError
from aws_nuke_exporter.exporter import AwsNukeExporter


class TestAwsNukeExporter(unittest.TestCase):

    def setUp(self):
        """Use a fake file path for the tests and mute the logger."""
        with patch('aws_nuke_exporter.exporter.JsonLogger') as MockLogger:
            MockLogger.return_value.mute.return_value = None
            self.exporter = AwsNukeExporter("dummy_path.log", "json", "dummy_output.json")

    def test_remove_ansi_codes(self):
        """Test that ANSI codes are removed from a string."""
        test_str = "\x1b[31mThis is a test string.\x1b[0m"
        clean_str = self.exporter._remove_ansi_codes(test_str)
        self.assertEqual(clean_str, "This is a test string.")

    def test_parse_line_structured_details(self):
        """Test that a line is correctly parsed from the AWS Nuke output."""
        test_line = "eu-west-1 - EC2Instance - i-xxxxxxx - [Key: Value, tag:Name: Sample] - status"
        expected_output = {
            "Region": "eu-west-1",
            "ResourceType": "EC2Instance",
            "ID": "i-xxxxxxx",
            "Details": {"Key": "Value", "Tag": {"Name": "Sample"}},
            "RemovalStatus": "status"
        }
        self.assertEqual(self.exporter._parse_line_structured_details(test_line), expected_output)

    def _parse(self, line):
        """Return the ID, details and removal status read from a line."""
        item = self.exporter._parse_line_structured_details(line + "\n")
        return item["ID"], item["Details"], item["RemovalStatus"]

    def test_parse_line_without_details(self):
        """Test that a resource type without properties is reported."""
        self.assertEqual(
            self._parse("us-east-1 - MediaConvertQueue - Default - cannot delete default queue"),
            ("Default", {}, "cannot delete default queue"))

    def test_parse_line_without_id(self):
        """Test that the details do not end up in the ID when aws-nuke prints no ID."""
        details = {"ClusterARN": "arn:cluster/zzz", "TaskARN": "arn:task/xxx"}
        for start in ("us-east-1 - ECSTask - ", "\x1b[1mus-east-1\x1b[0m - ECSTask - \x1b[3m", "us-east-1 - ECSTask -  - "):
            with self.subTest(start=start):
                self.assertEqual(
                    self._parse(start + '[ClusterARN: "arn:cluster/zzz", TaskARN: "arn:task/xxx"] - would remove'),
                    ("", details, "would remove"))
        self.assertEqual(self._parse("us-east-1 - ECSTask - [] - would remove"), ("", {}, "would remove"))
        self.assertEqual(self._parse('us-east-1 - ECSTask - [Name: "x - [y<<OutputTruncated>>'),
                         ("", {"Name": "x - [y<<OutputTruncated>>"}, "<<OutputTruncated>>"))

    def test_parse_line_with_quotes_in_value(self):
        """Test that only the quotes added by aws-nuke are removed from a value."""
        for key, read in (("patternString", lambda d: d["patternString"]),
                          ("role:Name", lambda d: d["Role"]["Name"]),
                          ("tag:Name", lambda d: d["Tag"]["Name"])):
            for value in ('src="[^"]*"', '"quoted"', '"', 'plain'):
                with self.subTest(key=key, value=value):
                    resource_id, details, status = self._parse(
                        f'us-east-1 - WAFRegionalRegexPatternString - [ID: "a1b2", {key}: "{value}"] - would remove')
                    self.assertEqual((resource_id, details["ID"], read(details), status),
                                     ("", "a1b2", value, "would remove"))

    def test_parse_line_with_separators_in_value(self):
        """Test that a value is kept whole when it holds what separates two properties or two fields."""
        for value in ("web, api", 'a "b", c', '"a", "b"', "a - b", "] - [", 'x["a"]', "a: b"):
            with self.subTest(value=value):
                self.assertEqual(
                    self._parse(f'us-east-1 - EC2Instance - i-1 - [Identifier: "i-1", Note: "{value}", tag:Note: "{value}"] - would remove'),
                    ("i-1", {"Tag": {"Note": value}, "Identifier": "i-1", "Note": value}, "would remove"))

    def test_parse_line_with_dash_in_id_without_details(self):
        """Test that the removal status is what follows the last separator."""
        for resource_id in ("prod - web", "a - b - c", "prod - [web]"):
            with self.subTest(resource_id=resource_id):
                self.assertEqual(self._parse(f"us-east-1 - ElasticBeanstalkApplication - {resource_id} - would remove"),
                                 (resource_id, {}, "would remove"))

    def test_parse_line_cut_between_properties(self):
        """Test that the last complete value is kept exactly when the next property is cut."""
        for cut in ("", ",", ", ", ", role:Pa", ", role:Path:"):
            for end, status in ((" - would remove", "would remove"), ("<<OutputTruncated>>", "<<OutputTruncated>>")):
                with self.subTest(cut=cut, end=end):
                    self.assertEqual(self._parse(f'global - IAMRolePolicy - a -> b - [PolicyName: "p"{cut}{end}'),
                                     ("a -> b", {"PolicyName": "p"}, status))

    def test_parse_line_with_brackets_or_dashes_in_id(self):
        """Test that an ID which looks like details or like a separator is kept whole."""
        for resource_id in ("[prod] CPU high", "[prod: eu] CPU high", "CPU - high"):
            with self.subTest(resource_id=resource_id):
                self.assertEqual(
                    self._parse(f'us-east-1 - CloudWatchAlarm - {resource_id} - [Name: "{resource_id}"] - would remove'),
                    (resource_id, {"Name": resource_id}, "would remove"))
        self.assertEqual(self._parse("us-east-1 - SQSQueue - [prod] queue - would remove"),
                         ("[prod] queue", {}, "would remove"))

    def test_parse_line_with_details_not_closed(self):
        """Test that the removal status is still found when only the end of the details is missing."""
        self.assertEqual(
            self._parse('global - IAMRolePolicyAttachment - a -> b - [RoleName: "a", RolePath: "/x - cannot detach from service roles'),
            ("a -> b", {"RoleName": "a", "RolePath": "/x"}, "cannot detach from service roles"))

    def test_parse_line_truncated_anywhere(self):
        """Test that a truncated line is always reported, without details in its ID or removal status."""
        for resource_id in ("a -> b", ""):
            start = "global - IAMRolePolicy - "
            rest = (f"{resource_id} - " if resource_id else "") + '[PolicyName: "p - q", role:Path: "/"] - would remove'
            for cut in range(len(rest)):
                for marker in ("<<OutputTruncated>>", ""):
                    with self.subTest(line=start + rest[:cut] + marker):
                        if not marker and ': "' not in rest[:cut]:
                            continue  # Nothing shows yet that the line has details
                        item = self.exporter._parse_line_structured_details(start + rest[:cut] + marker)
                        self.assertNotIn("[", item["ID"] + item["RemovalStatus"])
                        self.assertTrue(item["RemovalStatus"].endswith(marker))
                        if '"p - q"' in rest[:cut]:
                            self.assertEqual(item["ID"], resource_id)
                            self.assertEqual(item["Details"]["PolicyName"], "p - q")
                            self.assertLessEqual(set(item["Details"].get("Role", {})), {"Path"})

    def test_parse_line_ignores_log_messages(self):
        """Test that lines which are not resources are left out."""
        for line in ("", "Scan complete: 12 total, 3 nukeable, 9 filtered.", "Do you want to continue? - yes - ok"):
            with self.subTest(line=line):
                self.assertIsNone(self.exporter._parse_line_structured_details(line))

    def test_sample_output(self):
        """Test that the sample exports match what the tool produces from the sample report."""
        samples = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample_output")
        with tempfile.TemporaryDirectory() as directory:
            for output_format in ("json", "csv"):
                with self.subTest(output_format=output_format):
                    sample = os.path.join(samples, "sample_nuke_output")
                    destination = os.path.join(directory, f"export.{output_format}")
                    exporter = AwsNukeExporter(f"{sample}.txt", output_format, destination, self.exporter.logger)
                    exporter.process_aws_nuke_output()
                    with open(destination) as actual, open(f"{sample}.{output_format}") as expected:
                        self.assertEqual(actual.read(), expected.read())

    def test_export_to_json(self):
        """Create a fake JSON file and check that it contains the expected data and is deleted afterward."""
        test_data = {"eu-west-1": {"EC2Instance": [{"ID": "i-xxxxxxx"}]}}
        self.exporter.output_format = "json"
        self.exporter.destination = "test_output.json"
        self.exporter._export_to_json(test_data)
        self.assertTrue(os.path.isfile("test_output.json"))
        with open("test_output.json", "r") as f:
            data = json.load(f)
            self.assertEqual(data, test_data)
        os.remove("test_output.json")

        self.exporter.destination = "test_output.txt"  # Intentionally incorrect extension
        with self.assertRaises(ExportToJsonError):
            self.exporter._export_to_json(test_data)

    def test_export_to_csv(self):
        """Create a fake CSV file and check that it contains the expected data and is deleted afterward."""
        test_data = {"eu-west-1": {"EC2Instance": [{"ID": "i-xxxxxxx"}]}}
        self.exporter.output_format = "csv"
        self.exporter.destination = "test_output.csv"
        self.exporter._export_to_csv(test_data)
        self.assertTrue(os.path.isfile("test_output.csv"))
        with open("test_output.csv", "r") as f:
            reader = csv.DictReader(f)
            for row in reader:
                self.assertEqual(row["ID"], "i-xxxxxxx")
        os.remove("test_output.csv")

        self.exporter.destination = "test_output.txt"  # Intentionally incorrect extension
        with self.assertRaises(ExportToCsvError):
            self.exporter._export_to_csv(test_data)

    def test_ensure_correct_extension(self):
        """Test that the exporter raises an error when the extension is incorrect."""
        self.exporter.destination = "incorrect_extension.txt"
        with self.assertRaises(InvalidExtensionError):
            self.exporter._ensure_correct_extension(".json")


if __name__ == '__main__':
    unittest.main()
