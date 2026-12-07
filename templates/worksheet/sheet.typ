#set page(paper: "a4", margin: (x: 20mm, top: 18mm, bottom: 22mm), footer: context [
  #set text(size: 8pt, fill: luma(100))
  #footer_text #h(1fr) #counter(page).display()
])
#set text(size: 11pt)
#set par(leading: 0.65em)
#let mark(name) = [#metadata((name, counter(page).get().first())) <worksheet-position>]
#let answer(kind, height) = block(width: 100%, height: height, breakable: false)[
  #if kind != "blank" {
    let stride = if kind == "grid" { 5mm } else { 8mm }
    let rows = calc.floor(height / stride)
    for row in range(rows + 1) {
      place(top + left, dy: row * stride, line(length: 100%, stroke: 0.35pt + luma(195)))
    }
    if kind == "grid" {
      for column in range(35) {
        place(top + left, dx: column * stride, line(angle: 90deg, length: height, stroke: 0.35pt + luma(195)))
      }
    }
  }
]
