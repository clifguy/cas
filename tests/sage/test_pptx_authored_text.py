"""A deck's authored text is read once, or its absence is reported."""

import copy

import pytest
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.opc.package import Part
from pptx.opc.packuri import PackURI
from pptx.oxml import parse_xml
from pptx.util import Inches

from sage.source_adapters.pptx_adapter import PptxAdapter

_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_CHARTEX = "http://schemas.microsoft.com/office/drawing/2014/chartex"
_RELATIONSHIPS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_EQUATION = (
    '<a14:m xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main">'
    '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
    "<m:r><m:t>x</m:t></m:r></m:oMath></a14:m>"
)


def deck(title="T"):
    """A deck of one titled slide."""
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = title
    return presentation, slide


def text_box(shapes, words):
    box = shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    box.text_frame.text = words
    return box


def wrap(shape, *, newer=True):
    """Store a shape as PowerPoint stores one that holds an equation."""
    element = shape._element
    parent = element.getparent()
    position = parent.index(element)
    wrapper = parse_xml(
        f'<mc:AlternateContent xmlns:mc="{_MC}"><mc:Choice Requires="a14"/><mc:Fallback/>'
        "</mc:AlternateContent>"
    )
    older = copy.deepcopy(element)
    older.txBody.p_lst[0].r_lst[0].t.text = "older copy"
    wrapper[1].append(older)
    parent.remove(element)
    if newer:
        element.txBody.p_lst[0].append(parse_xml(_EQUATION))
        wrapper[0].append(element)
    else:
        wrapper.remove(wrapper[0])
    parent.insert(position, wrapper)


def chart(slide, title=None, alt_text=None):
    data = CategoryChartData()
    data.categories = ["a"]
    data.add_series("Series", (1,))
    place = (0, Inches(3), Inches(3), Inches(3))
    frame = slide.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, *place, data)
    frame.chart.has_title = title is not None
    if title:
        frame.chart.chart_title.text_frame.text = title
    if alt_text:
        frame._element.nvGraphicFramePr.cNvPr.set("descr", alt_text)
    return frame


def graphic(slide, uri, content=None):
    """Turn a chart's frame into a graphic of another type."""
    data = chart(slide)._element.find(".//{*}graphicData")
    data.set("uri", uri)
    data.remove(data[0])
    if content is not None:
        data.append(parse_xml(content))


async def _project(tmp_path, presentation, config=None):
    presentation.save(tmp_path / "a.pptx")
    return await PptxAdapter().project(tmp_path / "a.pptx", config)


async def test_ad_322_a_wrapped_text_box_is_read_once_in_place(tmp_path):
    """AD-322: The newer copy of a wrapped shape is read where the shape stands."""
    presentation, slide = deck()
    # All at one position, so only their order in the slide places them.
    text_box(slide.shapes, "first")
    wrapped = text_box(slide.shapes, "The area is")
    text_box(slide.shapes, "last")
    wrap(wrapped)
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == "first\nThe area is\nlast"
    assert result.projection_limitations == ("equations_not_extracted",)
    assert result.projection_complete is False


async def test_ad_322_a_wrapped_title_is_the_title(tmp_path):
    """AD-322: A slide's title is found inside its wrapper."""
    presentation, slide = deck("Energy of")
    text_box(slide.shapes, "body")
    wrap(slide.shapes.title)
    result = await _project(tmp_path, presentation)
    heading = result.headings[0]
    assert (heading.text, heading.content) == ("Slide 1: Energy of", "body")


async def test_ad_322_a_wrapped_shape_in_a_group_is_read_once(tmp_path):
    """AD-322: Wrappers inside a group are entered."""
    presentation, slide = deck()
    wrap(text_box(slide.shapes.add_group_shape().shapes, "in group"))
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == "in group"


async def test_ad_322_wrapped_notes_are_read(tmp_path):
    """AD-322: Speaker notes in a wrapper are read."""
    presentation, slide = deck()
    slide.notes_slide.notes_text_frame.text = "Say"
    wrap(slide.notes_slide.notes_placeholder)
    result = await _project(tmp_path, presentation)
    assert result.headings[1].content == "Say"
    assert result.projection_limitations == ("equations_not_extracted",)


async def test_ad_322_the_older_copy_is_read_where_it_is_the_only_one(tmp_path):
    """AD-322: A wrapper without a newer copy gives the older one."""
    presentation, slide = deck()
    wrap(text_box(slide.shapes, "x"), newer=False)
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == "older copy"
    assert result.projection_complete is not False


@pytest.mark.parametrize(
    ("title", "alt_text", "content"),
    [
        ("Sales", None, "Sales"),
        ("Sales", "A bar", "Sales\nA bar"),
        ("Sales", "Sales", "Sales"),
        (None, "A bar", "A bar"),
        (None, None, ""),
    ],
)
async def test_ad_323_a_chart_gives_its_title_and_alt_text(tmp_path, title, alt_text, content):
    """AD-323: A chart's title is read, and its data reported."""
    presentation, slide = deck()
    chart(slide, title, alt_text)
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == content
    assert result.projection_limitations == ("chart_data_not_extracted",)


async def test_ad_323_a_chart_title_taken_from_a_cell(tmp_path):
    """AD-323: A title that refers to a cell reads as the value stored with it."""
    presentation, slide = deck()
    text = chart(slide, "typed").chart._chartSpace.find(".//{*}title/{*}tx")
    text.remove(text[0])
    text.append(
        parse_xml(
            f'<c:strRef xmlns:c="{_CHART}"><c:f>S!A1</c:f><c:strCache><c:ptCount val="1"/>'
            '<c:pt idx="0"><c:v>Linked</c:v></c:pt></c:strCache></c:strRef>'
        )
    )
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == "Linked"


async def test_ad_323_a_chart_in_the_newer_format(tmp_path):
    """AD-323: The title of a chart in the newer format is read."""
    presentation, slide = deck()
    drawing = "http://schemas.openxmlformats.org/drawingml/2006/main"
    title = (
        f'<cx:chartSpace xmlns:cx="{_CHARTEX}" xmlns:a="{drawing}"><cx:chart><cx:title><cx:tx>'
        "<cx:rich><a:p><a:r><a:t>Funnel</a:t></a:r></a:p></cx:rich></cx:tx></cx:title></cx:chart>"
        "</cx:chartSpace>"
    )
    name = PackURI("/ppt/charts/chartEx1.xml")
    part = Part(name, "application/vnd.ms-office.chartex+xml", slide.part.package, title.encode())
    relation = slide.part.relate_to(part, f"{_CHARTEX}/chartEx")
    graphic(
        slide,
        _CHARTEX,
        f'<cx:chart xmlns:cx="{_CHARTEX}" xmlns:r="{_RELATIONSHIPS}" r:id="{relation}"/>',
    )
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == "Funnel"
    assert result.projection_limitations == ("chart_data_not_extracted",)


@pytest.mark.parametrize("fault", ["missing", "external", "damaged"])
async def test_ad_323_a_chart_whose_part_cannot_be_read_gives_no_title(tmp_path, fault):
    """AD-323: The deck is read without the title, and the chart is reported."""
    presentation, slide = deck()
    text_box(slide.shapes, "words")
    chart_type = f"{_CHARTEX}/chartEx"
    relation = "rId99"
    if fault == "external":
        relation = slide.part.relate_to("https://example.invalid/c.xml", chart_type, True)
    elif fault == "damaged":
        name = PackURI("/ppt/charts/chartEx1.xml")
        media_type = "application/vnd.ms-office.chartex+xml"
        part = Part(name, media_type, slide.part.package, b"<cx:chartSpace")
        relation = slide.part.relate_to(part, chart_type)
    graphic(
        slide,
        _CHARTEX,
        f'<cx:chart xmlns:cx="{_CHARTEX}" xmlns:r="{_RELATIONSHIPS}" r:id="{relation}"/>',
    )
    result = await _project(tmp_path, presentation)
    assert result.headings[0].content == "words"
    assert result.projection_limitations == ("chart_data_not_extracted",)


def comment(slide):
    name = PackURI("/ppt/comments/comment1.xml")
    part = Part(name, "application/vnd.ms-powerpoint.comments+xml", slide.part.package, b"<c/>")
    slide.part.relate_to(part, "http://schemas.microsoft.com/office/2018/10/relationships/comments")


# One of each kind of content that is not read, with the limitation it is reported as.
UNREAD = {
    "diagram": (
        lambda slide: graphic(slide, "http://schemas.openxmlformats.org/drawingml/2006/diagram"),
        "diagrams_not_extracted",
    ),
    "embedded": (
        lambda slide: graphic(slide, "http://schemas.openxmlformats.org/presentationml/2006/ole"),
        "embedded_objects_not_extracted",
    ),
    "comment": (comment, "comments_not_extracted"),
    "chart": (chart, "chart_data_not_extracted"),
    "equation": (lambda slide: wrap(text_box(slide.shapes, "words")), "equations_not_extracted"),
}


@pytest.mark.parametrize("kind", UNREAD)
async def test_ad_324_content_that_is_not_read_is_reported(tmp_path, kind):
    """AD-324: Each kind of unread content is named, alone."""
    add, limitation = UNREAD[kind]
    presentation, slide = deck()
    add(slide)
    result = await _project(tmp_path, presentation)
    assert result.projection_complete is False
    assert result.projection_limitations == (limitation,)


async def test_ad_324_a_slide_limit_is_reported(tmp_path):
    """AD-324: Slides past the limit are reported."""
    presentation, _ = deck()
    presentation.slides.add_slide(presentation.slide_layouts[5])
    result = await _project(tmp_path, presentation, {"max_slides": 1})
    assert result.projection_limitations == ("max_slides",)


async def test_ad_324_a_deck_read_in_full_is_complete(tmp_path):
    """AD-324: Text boxes, tables and notes leave the deck complete."""
    presentation, slide = deck()
    text_box(slide.shapes, "words")
    table = slide.shapes.add_table(1, 1, 0, 0, Inches(1), Inches(1)).table
    table.cell(0, 0).text = "cell"
    slide.notes_slide.notes_text_frame.text = "Say"
    result = await _project(tmp_path, presentation)
    assert result.projection_complete is not False
    assert result.projection_limitations == ()
