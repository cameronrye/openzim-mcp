Show an OpenStreetMap archive as a map in the chat: a place, what is
around it, or the way between two places. It works offline, from the maps
the user has loaded. The user sees a map they can move. You get the same
answer as text, so there is no need to repeat all of it.

`query` is one of:

- `<place>`, or coordinates such as `49.847, 6.098`
- `cafes near <place>`, or any other kind: hospitals, hotels, streets
- `directions from <place> to <place>`, by car; `walk from ... to ...` or
  `cycle from ... to ...` otherwise

`zim_file_path` is only needed when there are several maps: the name of
one, or the part no other has, such as `malta`. `limit` is how many places
to show, 10 unless given; `offset` skips those already shown.
