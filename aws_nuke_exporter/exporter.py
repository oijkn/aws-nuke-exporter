import argparse
import csv
import json
import re
import sys

from aws_nuke_exporter import __version__
from aws_nuke_exporter.exceptions import InvalidExtensionError, ExportToJsonError, ExportToCsvError, ProcessingError
from aws_nuke_exporter.json_logger import JsonLogger


class AwsNukeExporter:
    ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[\d*m")
    TRUNCATED = "<<OutputTruncated>>"
    LINE_PATTERN = re.compile(r"(\S+) - (\S+) - (.*)")
    # aws-nuke omits the ID or the Details of resource types that have none.
    # The lookahead tells the start of the Details from a "[" inside an ID.
    DETAILS_START_PATTERN = re.compile(rf'(?:(.*?) - )??\[(?=\] - |[^"\[\]]*(?:: "|{TRUNCATED}))(.*)')
    DETAILS_END_PATTERN = re.compile(rf'(|.*")\](?: - |[ -]*(?={TRUNCATED}|$))(.*)')
    CUT_DETAILS_PATTERN = re.compile(r'(.*) - ([^"]+)')
    CUT_AFTER_VALUE_PATTERN = re.compile(r'(?<!: )"(?:,[^"]*)?$')
    # aws-nuke escapes nothing, so a comma separates two properties only when a new key follows it
    PROPERTY_SEPARATOR_PATTERN = re.compile(r'(?<="), (?=[^"]*: ")')
    QUOTED_VALUE_PATTERN = re.compile(r'"?(.*?)"?')  # A value can hold quotes of its own
    ID_PATTERN = re.compile(r'(\S.*?)(?: - \[([^"]*: [^"]*)\])? - ((?! )(?:(?! - ).)+)$')

    def __init__(self, report_path, output_format="json", destination=None, logger=None):
        self.report_path = report_path
        self.output_format = output_format
        self.destination = destination or f"aws-nuke-exporter.{output_format}"
        self.logger = logger or JsonLogger(__name__)

    @staticmethod
    def _remove_ansi_codes(text):
        """Remove ANSI color codes from a string."""
        return AwsNukeExporter.ANSI_ESCAPE_PATTERN.sub("", text)

    @staticmethod
    def _parse_and_structure_details(details_array):
        """Parse and structure details from an array of strings."""
        details = {"Tag": {}}
        for detail in details_array:
            key, separator, value = detail.partition(": ")
            if not separator:  # Property cut before its value
                continue
            value = AwsNukeExporter.QUOTED_VALUE_PATTERN.fullmatch(value).group(1)
            if key.startswith("role:"):
                details.setdefault("Role", {})[key.split(":", 1)[1]] = value
            elif key.startswith("tag:"):
                details["Tag"][key.split(":", 1)[1]] = value
            else:
                details[key] = value
        return {k: v for k, v in details.items() if v}  # Remove empty sections

    def _drop_cut_property(self, details):
        """Leave out what follows the last complete property, or keep the details as they are if a value was cut."""
        text = details[:-len(self.TRUNCATED)] if details.endswith(self.TRUNCATED) else details
        complete = self.CUT_AFTER_VALUE_PATTERN.search(text)
        return text[:complete.start() + 1] if complete else details

    def _split_properties(self, details):
        """Split the details into properties."""
        return self.PROPERTY_SEPARATOR_PATTERN.split(details) if '"' in details else details.split(", ")

    def _split_id_details_status(self, text):
        """Split the end of a line into ID, details and removal status, any of which can be missing."""
        start = self.DETAILS_START_PATTERN.match(text)
        if start:
            resource_id, details = start.groups()
            end = self.DETAILS_END_PATTERN.match(details)
            if end:
                return (resource_id, *end.groups())
            status = self.TRUNCATED if details.endswith(self.TRUNCATED) else ""
            cut = self.CUT_DETAILS_PATTERN.fullmatch(details)
            if cut and not status:
                details, status = cut.groups()
            return resource_id, self._drop_cut_property(details), status

        match = self.ID_PATTERN.match(text)
        if match:
            return match.groups()
        if text.endswith(self.TRUNCATED):
            return text, "", self.TRUNCATED
        return None

    def _parse_line_structured_details(self, line):
        """Parse a line from the AWS Nuke output."""
        clean_line = self._remove_ansi_codes(line).rstrip("\n")
        match = self.LINE_PATTERN.match(clean_line)
        if not match:
            return None

        region, resource_type, text = match.groups()
        fields = self._split_id_details_status(text)
        if not fields:
            return None

        resource_id, details, status = fields
        return {
            "Region": region,
            "ResourceType": resource_type,
            "ID": resource_id or "",
            "Details": self._parse_and_structure_details(self._split_properties(details)) if details else {},
            "RemovalStatus": status,
        }

    def _export_data(self, data):
        """Export data to the specified format."""
        if self.output_format == "json":
            self._export_to_json(data)
        elif self.output_format == "csv":
            self._export_to_csv(data)

    def _export_to_csv(self, data):
        """Export data to CSV format."""
        try:
            self._ensure_correct_extension(".csv")
            fields = ["Region", "ResourceType", "ID", "Details", "RemovalStatus"]
            with open(self.destination, mode="w", newline="", encoding="utf-8") as csv_file:
                writer = csv.DictWriter(csv_file, fieldnames=fields)
                writer.writeheader()
                for region, resources in data.items():
                    for resource_type, resource_list in resources.items():
                        for resource in resource_list:
                            writer.writerow(resource)
            self.logger.info("Data successfully exported to CSV")
        except Exception as e:
            raise ExportToCsvError(f"failed to export data to CSV, {e}")

    def _export_to_json(self, data):
        """Export data to JSON format and sort the keys."""
        try:
            self._ensure_correct_extension(".json")
            with open(self.destination, "w") as file:
                sorted_data = {
                    key: {k: v for k, v in sorted(region.items(), key=lambda item: item[0])}
                    for key, region in data.items()
                }
                json.dump(sorted_data, file, indent=4)
            self.logger.info("Data successfully exported to JSON")
        except Exception as e:
            raise ExportToJsonError(f"failed to export data to JSON, {e}")

    def _ensure_correct_extension(self, extension):
        """Ensure the destination file has the correct extension."""
        if not self.destination.endswith(extension):
            raise InvalidExtensionError(f"destination file must end with {extension}")

    def process_aws_nuke_output(self):
        """Process the AWS Nuke output file."""
        self.logger.info("Processing AWS Nuke Exporter")
        with open(self.report_path) as file:
            lines = [self._parse_line_structured_details(line) for line in file]

        data = {}
        for item in filter(None, lines):
            region_resources = data.setdefault(item["Region"], {})
            region_resources.setdefault(item["ResourceType"], []).append(item)

        self._export_data(data)
        self.logger.info("AWS Nuke Exporter processed successfully")


def main():
    try:
        parser = argparse.ArgumentParser(
            description=f"AWS Nuke Exporter - Tool for parsing and exporting AWS Nuke outputs in JSON or CSV formats. Version: {__version__}",
            formatter_class=argparse.ArgumentDefaultsHelpFormatter
        )
        parser.add_argument("report_path", help="Path to the file containing the aws-nuke output")
        parser.add_argument("-f", "--format", choices=["json", "csv"], default="json", help="Output format")
        parser.add_argument("-d", "--destination", help="Path for the exported data file")
        parser.add_argument("-q", "--quiet", action="store_true", help="Run in quiet mode, no logs will be printed to stdout")
        parser.add_argument("-v", "--version", action="version", version=f"{__version__}", help="Display the version of the tool")

        args = parser.parse_args()
        logger = JsonLogger(__name__)

        if args.quiet:
            logger.mute()

        exporter = AwsNukeExporter(args.report_path, args.format, args.destination, logger)
        exporter.process_aws_nuke_output()
    except (InvalidExtensionError, ExportToJsonError, ExportToCsvError, ProcessingError) as e:
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
