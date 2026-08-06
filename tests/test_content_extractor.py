from unittest.mock import MagicMock

from src.services.content_extractor import ContentExtractor


def test_content_extractor_reads_page_and_element_markup() -> None:
    driver = MagicMock(page_source="<html>page</html>")
    element = driver.find_element.return_value
    element.get_attribute.return_value = "<main>content</main>"

    extractor = ContentExtractor(driver)

    assert extractor.get_content() == "<html>page</html>"
    assert extractor.get_element_content("css selector", "main") == "<main>content</main>"
    driver.find_element.assert_called_once_with("css selector", "main")


def test_content_extractor_normalizes_missing_and_multiple_markup() -> None:
    driver = MagicMock()
    first = MagicMock()
    second = MagicMock()
    first.get_attribute.return_value = "<p>one</p>"
    second.get_attribute.return_value = None
    driver.find_element.return_value.get_attribute.return_value = None
    driver.find_elements.return_value = [first, second]

    extractor = ContentExtractor(driver)

    assert extractor.get_element_content("id", "missing") == ""
    assert extractor.get_elements_content("tag name", "p") == ["<p>one</p>", ""]
