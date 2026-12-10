package domain

import (
	_ "embed"
	"encoding/json"
	"slices"
)

//go:embed lifecycle.json
var transitionData []byte

var transitions = func() map[string][]string {
	var graph map[string][]string
	if err := json.Unmarshal(transitionData, &graph); err != nil {
		panic(err)
	}
	return graph
}()

// AllowsTransition checks the structural edge. A future deployment writer
// must separately verify the generation, ownership and observed evidence.
func AllowsTransition(from, to string) bool {
	return slices.Contains(transitions[from], to)
}
