package control

import (
	"context"
	"encoding/json"
	"time"
)

const (
	// outputCardTimeout keeps the sound card report prompt while Core is busy.
	outputCardTimeout = time.Second
	// rendererListLimit has room for every renderer Core knows, offline ones included.
	rendererListLimit = 256 << 10
)

// OutputCard is the sound card this box's renderer is set to play through.
type OutputCard struct {
	ID string `json:"card_id"`
	// Name is empty until the renderer has seen the card.
	Name    string `json:"name"`
	Present bool   `json:"present"`
}

// RendererOutput asks Core which sound card this box's own renderer plays
// through. Safe for concurrent use.
type RendererOutput struct {
	core     *CoreAPI
	renderer func() string
}

func NewRendererOutput(core *CoreAPI, renderer func() string) *RendererOutput {
	return &RendererOutput{core, renderer}
}

// Card is nil while Core or the renderer does not answer, and for a renderer
// that names no card or is too old to say.
func (o *RendererOutput) Card(ctx context.Context) *OutputCard {
	id := o.renderer()
	if id == "" || o.core.identity() == "" {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, outputCardTimeout)
	defer cancel()
	body, ok := o.core.get(ctx, "/renderer/list", rendererListLimit)
	if !ok {
		return nil
	}
	var answer struct {
		Renderers []struct {
			ID     string      `json:"renderer_id"`
			Status string      `json:"status"`
			Output *OutputCard `json:"output_device"`
		} `json:"renderers"`
	}
	if json.Unmarshal(body, &answer) != nil {
		return nil
	}
	for _, r := range answer.Renderers {
		if r.ID == id && r.Status == "connected" && r.Output != nil && r.Output.ID != "" {
			return r.Output
		}
	}
	return nil
}
